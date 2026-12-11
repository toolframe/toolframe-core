"""Foreground log routing for Core, Uvicorn and managed workers."""

import asyncio
import copy
import json
import logging
import os
import sys
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime

from toolframe_sdk.logging import record_attributes

from .config import LoggingSettings
from .logfiles import RotatingLogFile
from .redaction import redact


def style(text, code, stream):
    if stream.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb":
        return f"\033[{code}m{text}\033[0m"
    return text


_PROBLEMS = {
    "failed": (logging.ERROR, "Worker failed"),
    "blocked": (logging.WARNING, "Required plugin unavailable"),
    "cleanup_failed": (logging.ERROR, "Worker cleanup failed"),
}


class EventFormatter(logging.Formatter):
    def __init__(self, output_format, *, terminal):
        super().__init__()
        self.output_format = output_format
        self.terminal = terminal

    def format(self, record):
        event = record.local_event
        if self.output_format == "jsonl":
            return json.dumps(event, ensure_ascii=False, default=str)
        attrs = event["attributes"]
        level = event["level"]
        if level == "WARNING":
            level = "WARN"
        state = (
            attrs.get("toolframe.plugin.state")
            if record.name == "toolframe.core"
            else None
        )
        plugin = attrs.get("toolframe.plugin.id") or attrs.get(
            "toolframe.target.plugin.id"
        )
        message = state or event["message"]
        if state in _PROBLEMS:
            reason = attrs.get("error.type") or _PROBLEMS[state][1]
            message = f"{state} · {reason.replace('_', ' ')}"
        if stack := attrs.get("exception.stacktrace"):
            message += "\n" + str(stack)
        message = " ".join(message.splitlines())
        if self.terminal:
            if level in {"WARN", "ERROR", "CRITICAL"}:
                level = style(level, 33 if level == "WARN" else 31, sys.stderr)
            parts = (level, plugin, message)
        else:
            parts = (event["timestamp"], level, event["logger"], plugin, message)
        return "  ".join(str(part) for part in parts if part)


class LocalLogRouter(logging.Handler):
    def __init__(self, outputs, redact):
        super().__init__()
        self.outputs = outputs
        self.redact = redact

    def emit(self, record):
        state = (
            record.__dict__.get("toolframe.plugin.state")
            if record.name == "toolframe.core"
            else None
        )
        severity = _PROBLEMS[state][0] if state in _PROBLEMS else record.levelno
        outputs = [output for output in self.outputs if severity >= output.level]
        if not outputs:
            return
        # OTLP and other handlers can receive the original record independently.
        local = copy.copy(record)
        if hasattr(local, "worker_event"):
            event = local.worker_event
        else:
            if (
                local.name == "uvicorn.access"
                and isinstance(local.args, tuple)
                and len(local.args) == 5
            ):
                client, method, path, version, status = local.args
                local.args = (client, method, path.partition("?")[0], version, status)
            event = {
                "timestamp": datetime.fromtimestamp(local.created, UTC).isoformat(),
                "level": logging.getLevelName(severity),
                "logger": local.name,
                "message": local.getMessage(),
                "attributes": record_attributes(local),
            }
            for key in ("trace_id", "span_id"):
                if key in local.__dict__:
                    event[key] = local.__dict__[key]
        local.local_event = self.redact(event) if self.redact else event
        for output in outputs:
            output.handle(local)


class ServiceLogger(logging.Logger):
    def __init__(self, settings, router):
        super().__init__("toolframe.console", logging.DEBUG)
        self.addHandler(router)
        self.worker_output = settings.worker_output
        self.worker_debug = any(
            output.level <= logging.DEBUG for output in router.outputs
        )

    def worker_line(
        self, plugin, generation, line, framed, *, private_values=frozenset()
    ):
        marked = line.startswith("\x1e")
        event = None
        if marked or (not framed and line.startswith("{")):
            try:
                event = json.loads(line.removeprefix("\x1e"))
            except ValueError, RecursionError:
                pass
        identity = {
            "toolframe.plugin.id": plugin,
            "toolframe.plugin.generation": generation,
        }
        if isinstance(event, dict) and isinstance(
            attrs := event.get("attributes"), dict
        ):
            level = (
                logging.getLevelNamesMapping().get(event.get("level"))
                if isinstance(event.get("level"), str)
                else None
            )
            if (
                level is not None
                and all(
                    isinstance(event.get(key), str)
                    for key in ("logger", "message", "timestamp")
                )
                and (
                    marked
                    or (
                        event["logger"] == f"toolframe.plugin.{plugin}"
                        and attrs.get("toolframe.plugin.id") == plugin
                        and attrs.get("toolframe.plugin.generation") == generation
                    )
                )
            ):
                if private_values:
                    event["message"] = redact(
                        event["message"], private_values, field="message"
                    )
                    attrs = redact(attrs, private_values)
                event["attributes"] = {**attrs, **identity}
                self.log(level, event["message"], extra={"worker_event": event})
                return
        if self.worker_output:
            if private_values:
                line = redact(line, private_values, field="lines")
            self.info(
                "%s", line, extra={**identity, "toolframe.worker.stream": "stderr"}
            )


@contextmanager
def console_logging(settings=None, *, home=None, redact=None):
    settings = settings or LoggingSettings()
    with ExitStack() as stack:
        outputs = []
        if settings.stdio.enabled:
            handler = logging.StreamHandler(sys.stderr)
            stack.callback(handler.close)
            handler.setLevel(settings.stdio.level or settings.level)
            handler.setFormatter(EventFormatter(settings.stdio.format, terminal=True))
            outputs.append(handler)
        if settings.file.enabled:
            handler = RotatingLogFile(home, settings.file)
            stack.callback(handler.close)
            handler.setLevel(settings.file.level or settings.level)
            handler.setFormatter(EventFormatter(settings.file.format, terminal=False))
            outputs.append(handler)
            loop = asyncio.get_running_loop()

            def maintain():
                nonlocal timer
                handler.maintain()
                timer = loop.call_later(60, maintain)

            timer = loop.call_later(60, maintain)
            stack.callback(lambda: timer.cancel())

        router = LocalLogRouter(outputs, redact)
        stack.callback(router.close)
        console = ServiceLogger(settings, router)
        threshold = min(
            (output.level for output in outputs), default=logging.CRITICAL + 1
        )
        for name in ("uvicorn.error", "uvicorn.access"):
            server_log = logging.getLogger(name)
            stack.callback(setattr, server_log, "handlers", server_log.handlers)
            stack.callback(server_log.setLevel, server_log.level)
            stack.callback(setattr, server_log, "propagate", server_log.propagate)
            server_log.handlers = [router]
            server_log.setLevel(
                threshold
                if name != "uvicorn.access" or settings.http_access
                else logging.CRITICAL + 1
            )
            server_log.propagate = False
        yield console

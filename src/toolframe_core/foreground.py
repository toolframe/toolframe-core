"""Terminal output and lifecycle of the foreground HTTP server."""

import asyncio
import logging
import os
import signal
import sys
from contextlib import contextmanager

import uvicorn

from . import __version__
from .network import client_host, http_url


def _style(text, code, stream):
    if stream.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb":
        return f"\033[{code}m{text}\033[0m"
    return text


_PROBLEMS = {
    "failed": ("ERROR", "Worker failed"),
    "blocked": ("WARN", "Required plugin unavailable"),
    "cleanup_failed": ("ERROR", "Worker cleanup failed"),
}


class ConsoleFormatter(logging.Formatter):
    def format(self, record):
        fields = record.__dict__
        state = fields.get("toolframe.plugin.state")
        plugin = fields.get("toolframe.target.plugin.id")
        level = "WARN" if record.levelno == logging.WARNING else record.levelname
        if state in _PROBLEMS:
            level, fallback = _PROBLEMS[state]
            reason = fields.get("error.type", fallback).replace("_", " ")
            message = f"{state} · {reason}"
        else:
            message = state or " ".join(super().format(record).splitlines())
        if level in {"WARN", "ERROR", "CRITICAL"}:
            level = _style(level, 33 if level == "WARN" else 31, sys.stderr)
        return "  ".join(part for part in (level, plugin, message) if part)


@contextmanager
def console_logging(verbose):
    threshold = logging.INFO if verbose else logging.WARNING
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ConsoleFormatter())
    handler.addFilter(
        lambda record: (
            record.levelno >= threshold
            or record.__dict__.get("toolframe.plugin.state") in _PROBLEMS
        )
    )
    console = logging.Logger("toolframe.console")  # noqa: LOG001 - private to this invocation
    console.addHandler(handler)
    server_log = logging.getLogger("uvicorn.error")
    handlers, level, propagate = (
        server_log.handlers,
        server_log.level,
        server_log.propagate,
    )
    server_log.handlers = [handler]
    server_log.setLevel(threshold)
    server_log.propagate = False
    try:
        yield console
    finally:
        server_log.handlers = handlers
        server_log.setLevel(level)
        server_log.propagate = propagate
        handler.close()


def print_startup(control, port, verbose):
    application = control.composition.application
    host = control.listen_host
    plugins = sorted(
        name for name, item in control.composition.plugins.items() if item.enabled
    )
    enabled = (
        "unavailable" if control.configuration_error else ", ".join(plugins) or "none"
    )
    url = http_url(client_host(host), port)
    lines = [
        f"{_style(application.name, 1, sys.stdout)} · Toolframe Core {__version__}",
        _style(url, 36, sys.stdout),
        f"Enabled plugins  {enabled}",
    ]
    if verbose:
        lines.extend(
            (
                f"Application ID   {application.id}",
                f"Application home {control.home}",
                f"Configuration    {control.config.path}",
                f"Listening on     {http_url(host, port)}",
                f"Management token {control.home / '.toolframe/management.token'}",
                "Readiness        toolframe status --check",
            )
        )
    lines.append("Ctrl+C to stop")
    print("\n".join(lines), flush=True)


class ForegroundServer(uvicorn.Server):
    def __init__(self, config, control, verbose):
        super().__init__(config)
        self.control = control
        self.verbose = verbose

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            port = self.config.port
            if not port:
                port = self.servers[0].sockets[0].getsockname()[1]
                self.control.write_endpoint(port)
            print_startup(self.control, port, self.verbose)

    def handle_exit(self, sig, frame):
        if not self.should_exit:
            # Avoid writing to a buffered stream from inside its signal handler.
            asyncio.get_running_loop().call_soon_threadsafe(self._stopping, sig)
            if sig == signal.SIGINT:
                # The first interrupt is a successful stop. Let Uvicorn handle
                # repeated interrupts and replay other signals to their owners.
                self.should_exit = True
                return
        super().handle_exit(sig, frame)

    @staticmethod
    def _stopping(sig):
        echoed = sig == signal.SIGINT and sys.stdin.isatty() and sys.stdout.isatty()
        print("\nStopping…" if echoed else "Stopping…", flush=True)

    @property
    def stopped_cleanly(self):
        return (
            self.started
            and not self.force_exit
            and not self.lifespan.should_exit
            and self.control.clean_shutdown
        )

    @contextmanager
    def capture_signals(self):
        with super().capture_signals():
            yield
            # Report after the server and lifespan finish, before signal replay.
            if self.stopped_cleanly:
                print("Stopped.", flush=True)

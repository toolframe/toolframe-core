"""Bounded, opt-in watch reporting, independent of service and worker logs."""

import fcntl
import json
import os
import re
import shlex
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

from toolframe_sdk import PluginError

from .diagnostic_actions import explain


def check_destination(home, path):
    # Check before Host.create touches the journal, endpoint, credentials or lock.
    target = path.resolve()
    if (
        str(path) == "-"
        or path.is_symlink()
        or target.suffix == ".lock"
        or target == home / "toolframe.toml"
        or target.is_relative_to(home / "data")
        or target.is_relative_to(home / ".toolframe")
        or (target.exists() and not target.is_file())
    ):
        raise PluginError(
            "invalid_request",
            "Choose a regular file for --watch-events outside application state and locks.",
        )
    return target


def _check_history(stream):
    # Bound memory even for a long-lived or malformed output file.
    stream.seek(0)
    while line := stream.readline(65537):
        if not line.endswith("\n") or len(line) > 65536:
            raise ValueError
        row = json.loads(line)
        if not (
            isinstance(row, dict)
            and row.get("schema") == "toolframe.watch"
            and row.get("schema_version") == 1
            and row.get("event")
            in ("watching", "skipped", "progress", "result", "idle")
            and isinstance(row.get("host_run"), str)
        ):
            raise ValueError
    if not stream.tell():
        raise ValueError


class WatchOutput:
    def __init__(self, host):
        self.host = host
        self.path = None
        self.stream = None

    def open(self, path, roots):
        try:
            target = check_destination(self.host.home, path)
            if any(target.is_relative_to(root) for root in roots):
                raise PluginError(
                    "invalid_request",
                    "Place --watch-events outside watched source directories.",
                )
            flags = os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(target, flags | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
            except FileExistsError:
                fd = os.open(target, flags)
                created = False
            stream = os.fdopen(fd, "a+", encoding="utf-8")
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not created:
                    _check_history(stream)
                self.stream = stream
                self.path = target
            except BaseException:
                stream.close()
                raise
        except (OSError, ValueError, RecursionError) as exc:
            raise PluginError(
                "invalid_request",
                "Use --watch-events with a new file or an existing Toolframe watch JSONL file in a writable directory.",
            ) from exc

    def close(self):
        if self.stream is not None:
            with suppress(OSError):
                self.stream.close()
            self.stream = None

    def emit(self, name, event, **fields):
        if self.stream is not None:
            row = {
                "schema": "toolframe.watch",
                "schema_version": 1,
                "timestamp": datetime.now(UTC).isoformat(),
                "host_run": self.host.host_run,
                "plugin_id": name,
                "event": event,
                **fields,
            }
            try:
                self.stream.write(json.dumps(row, separators=(",", ":")) + "\n")
                self.stream.flush()
            except OSError:
                self.close()
                self._print(
                    "Watch event file unavailable. Continuing without JSONL output."
                )
        if self.host.console is not None:
            parts = [f"Watch {name}" if name else "Watch"]
            if event in {"progress", "result"}:
                parts += [fields["source_hash"][:12], fields["action"], fields["phase"]]
                if event == "result":
                    parts.append(fields["status"])
                    if active := fields["active_candidate"]:
                        parts.append(
                            f"active {active[:12]} / {fields['generation'][:12]}"
                        )
            else:
                parts.append(event)
            if issue := fields.get("diagnostic"):
                parts.append(issue["message"])
                location = issue.get("location", {})
                if file := location.get("file"):
                    parts.append(
                        f"{file}:{location['line']}" if "line" in location else file
                    )
                if issue.get("actions"):
                    parts.append(shlex.join(issue["actions"][-1]["argv"]))
            self._print(" · ".join(parts))

    @staticmethod
    def _print(message):
        # A closed terminal must never change the result of a lifecycle operation.
        with suppress(OSError):
            print(message, file=sys.stderr, flush=True)


_MESSAGES = {
    "cancelled": "Watch operation cancelled.",
    "migration_required": "Review the pending migration before changing the store.",
    "dependency_unavailable": "A required service or provider is unavailable.",
    "failed_recovered": "Activation failed. The previous candidate was restarted.",
    "source_changed": "Source changed during capture. Waiting for stable content.",
    "stale_plan": "The application changed during preparation.",
    "not_active": "The prepared candidate is not active.",
    "configuration_invalid": "Check the application configuration.",
    "config_invalid": "Check the plugin configuration.",
    "invalid_config": "Check the plugin configuration.",
    "forward_repair_required": "Inspect the previous schema change before continuing.",
}
_PHASE_MESSAGES = {
    "capture_validate": "Check the local source and project metadata.",
    "web_prepare": "Web preparation failed. Check the asset manifest and its inputs.",
    "build": "Wheel build failed. Check the project metadata and build backend.",
    "environment": "Could not prepare the plugin environment.",
    "validate": "Check the plugin entry point, definition and configuration.",
    "prepare_resources": "Check the plugin resources and presentation providers.",
}


def diagnostic(operation, phase, error):
    # Build tools and arbitrary plugin code can include credentials in exceptions.
    # Use closed messages and structured locations, never free-form output.
    code = error["code"]
    if code not in _MESSAGES and code not in {
        "handler_failed",
        "package_command_failed",
        "source_invalid",
        "identity_mismatch",
        "resource_target_invalid",
        "validation_failed",
        "cleanup_failed",
        "recovery_failed",
    }:
        code = "operation_failed"
    name = operation["target"]
    issue = {
        "code": code,
        "message": _MESSAGES.get(code)
        or _PHASE_MESSAGES.get(phase, "Inspect the failed operation."),
        "details": {"plugin_id": name},
    }
    location = issue["details"]
    if code in {"configuration_invalid", "config_invalid", "invalid_config"}:
        location["file"] = "toolframe.toml"
    message = error.get("message", "")
    if code == "failed_recovered":
        # Recovery wraps the original activation error. Extract only the same
        # bounded Python location that we expose for validation failures.
        message = error.get("details", {}).get("error", "")
    if phase in {"capture_validate", "build", "web_prepare"}:
        location["file"] = (
            "web-assets.toml" if phase == "web_prepare" else "pyproject.toml"
        )
        if match := re.search(r"\(at line (\d{1,8}), column (\d{1,8})\)", message):
            location.update(line=int(match[1]), column=int(match[2]))
    elif (phase == "validate" or code == "failed_recovered") and (
        match := re.search(r"\(([\w.-]{1,128}\.py), line (\d{1,8})\)$", message)
    ):
        location.update(file=match[1], line=int(match[2]))
    return issue


@dataclass
class WatchBuild:
    output: WatchOutput
    operation: dict
    source_hash: str
    phase: str = "planning"
    candidate: str | None = None

    def _emit(self, event, status, **fields):
        self.output.emit(
            self.operation["target"],
            event,
            operation_id=self.operation["id"],
            action=self.operation["kind"],
            source_hash=self.source_hash,
            phase=self.phase,
            status=status,
            **fields,
        )

    def progress(self, phase):
        self.phase = phase
        self._emit("progress", "running")

    def failure(self, error):
        return diagnostic(self.operation, self.phase, error)

    def finish(self, status, *, result=None, error=None):
        host = self.output.host
        name = self.operation["target"]
        runtime = host.runtimes.get(name)
        active = (
            runtime if runtime and runtime.admitted and name not in host.gated else None
        )
        if status == "succeeded":
            validation = result.get("validation", {})
            if validation.get("migration_required"):
                error = self.failure({"code": "migration_required"})
            elif validation.get("blockers"):
                error = self.failure({"code": "dependency_unavailable"})
            elif self.operation["kind"] == "reload" and (
                not active or active.candidate["id"] != self.candidate
            ):
                error = self.failure({"code": "not_active"})
        if error and error["code"] in {
            "migration_required",
            "dependency_unavailable",
            "not_active",
        }:
            status = "blocked"
        issue = None
        if error:
            issue = {**error, "location": error["details"]}
            explain(issue, host.home, self.operation)
            issue.pop("details")
        self._emit(
            "result",
            status,
            candidate=self.candidate,
            active_candidate=active.candidate["id"] if active else None,
            generation=active.generation if active else None,
            diagnostic=issue,
        )

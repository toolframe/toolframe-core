"""Own a worker process, its protocol channel, stderr tail and actual exit."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections import deque

from toolframe_sdk import MAX_FRAME_BYTES, PluginError
from toolframe_sdk.plugin_env import PLUGIN_ENV_PREFIX
from toolframe_sdk.rpc import RpcPeer

from .plugin_settings import private_environment, reserved_config_key
from .redaction import REDACTED, redact

DEFAULT_RPC_TIMEOUT = 30


def child_environment():
    """Build and preflight processes receive no plugin-scoped or telemetry settings."""
    return {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "PYTHONPATH",
            "PYTHONHOME",
            "TOOLFRAME_ACCESS_MODE",
            "TOOLFRAME_MCP_KEY",
        )
        and not key.startswith(
            ("TOOLFRAME_CORE_", "TOOLFRAME_LOGGING_", PLUGIN_ENV_PREFIX, "OTEL_")
        )
        and key not in {"TOOLFRAME_TRACING_ENABLED", "TOOLFRAME_LOGS_LEVEL"}
    }


class WorkerProcess:
    def __init__(
        self,
        process,
        handler,
        *,
        log_callback=None,
        service_log=None,
        tracing=None,
        trace_attributes=None,
        private_values=frozenset(),
    ):
        self.process = process
        self.expected_exit = False
        self.activation_confirmed = False
        self.logs = deque(maxlen=200)
        self.log_callback = log_callback
        self.service_log = service_log
        self.framed_logs = False
        self.private_values = private_values
        self.trace_attributes = trace_attributes or {}
        self.peer = RpcPeer(
            process.stdout,
            process.stdin,
            handler,
            tracing=tracing,
            trace_attributes={
                "toolframe.target.plugin.id": self.trace_attributes.get(
                    "toolframe.plugin.id", ""
                ),
                "toolframe.target.generation": self.trace_attributes.get(
                    "toolframe.plugin.generation", ""
                ),
            },
        )
        self.reader_task = asyncio.create_task(self.peer.run())
        self.log_task = asyncio.create_task(self._logs())

    @classmethod
    async def start(
        cls,
        python,
        entrypoint,
        handler,
        *,
        cwd,
        log_callback=None,
        service_log=None,
        host_token=None,
        plugin_id=None,
        tracing=None,
        trace_attributes=None,
    ):
        environment = child_environment()
        private = private_environment(plugin_id, os.environ) if plugin_id else {}
        environment.update(private)
        if tracing:
            environment.update(
                tracing.child_environment(
                    (trace_attributes or {}).get("service.name", "toolframe.worker")
                )
            )
        process = await asyncio.create_subprocess_exec(
            str(python),
            "-I",
            "-u",
            "-m",
            "toolframe_sdk.worker",
            "--entrypoint",
            entrypoint,
            *(["--host-token", host_token] if host_token else []),
            cwd=cwd,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_FRAME_BYTES,
            start_new_session=True,
        )
        return cls(
            process,
            handler,
            log_callback=log_callback,
            service_log=service_log,
            tracing=tracing,
            trace_attributes=trace_attributes,
            private_values=frozenset(value for value in private.values() if value),
        )

    @property
    def pid(self):
        return self.process.pid

    async def _logs(self):
        buffer = bytearray()
        truncated = False
        while chunk := await self.process.stderr.read(4096):
            parts = chunk.split(b"\n")
            for index, part in enumerate(parts):
                buffer.extend(part)
                limit = MAX_FRAME_BYTES if self.service_log and not truncated else 4096
                if len(buffer) > limit:
                    del buffer[:-4096]
                    truncated = True
                if index < len(parts) - 1:
                    self._log_line(buffer, truncated)
                    buffer.clear()
                    truncated = False
        if buffer:
            self._log_line(buffer, truncated)

    def _log_line(self, buffer, truncated):
        line = buffer.decode(errors="replace")
        tail = buffer.removeprefix(b"\x1e")[-4096:].decode(errors="replace")
        if self.private_values:
            tail = redact(tail, self.private_values, field="lines")
        self.logs.append(tail)
        if self.log_callback:
            self.log_callback(tail)
        if self.service_log:
            self.service_log.worker_line(
                self.trace_attributes["toolframe.plugin.id"],
                self.trace_attributes["toolframe.plugin.generation"],
                "… " + line if truncated else line,
                self.framed_logs,
                private_values=self.private_values,
            )

    async def request(self, method, params=None, *, timeout=DEFAULT_RPC_TIMEOUT):
        if method == "runtime.describe":
            params = {**(params or {}), "logging": self.trace_attributes}
            if self.peer.tracing:
                params["tracing"] = self.trace_attributes
            if self.service_log:
                params["local_logging"] = {"debug": self.service_log.worker_debug}
        try:
            result = await self.peer.request(method, params, timeout=timeout)
        except PluginError as error:
            if not self.private_values:
                raise
            safe = redact(error.as_dict(), self.private_values)
            raise PluginError(error.code, safe["message"], safe["details"]) from None
        if method == "runtime.activate":
            self.activation_confirmed = True
        if method == "runtime.describe":
            self.framed_logs = result.get("framed_logs") is True
        elif self.private_values and method in {"runtime.activate", "runtime.health"}:
            # A profile can itself be named "ready" or match a plugin ID. Mask
            # diagnostic text before journaling while preserving control fields.
            for key in result:
                if reserved_config_key(key):
                    result[key] = REDACTED
                elif key in {
                    "message",
                    "error",
                    "errors",
                    "reason",
                    "details",
                    "traceback",
                }:
                    result[key] = redact(
                        result[key], self.private_values, field="message"
                    )
        return result

    async def close(self, timeout=10, *, activated=True, allow_exited=False):
        # A crashed worker may be replaced only after its entire process group
        # is gone. A worker that fails during this disposal still fails cleanup.
        exited_before_disposal = self.process.returncode is not None
        self.expected_exit = True
        if self.process.returncode is None:
            if activated:
                try:
                    await self.request("runtime.dispose", timeout=timeout)
                except PluginError as error:
                    # The SDK has no instance to dispose if the factory failed
                    # to load. Still require EOF, a clean exit and no descendants.
                    if self.activation_confirmed or error.code != "not_active":
                        raise
            self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), timeout)
            except TimeoutError as error:
                raise PluginError(
                    "cleanup_failed",
                    "Worker did not exit after disposal",
                    {"pid": self.pid},
                ) from error
        await self.peer.close()
        if group_exists(self.pid):
            raise PluginError(
                "cleanup_failed",
                "Worker process group still has descendants",
                {"pgid": self.pid},
            )
        await asyncio.wait_for(
            asyncio.gather(self.reader_task, self.log_task, return_exceptions=True),
            timeout,
        )
        if self.process.returncode not in (0, None) and not (
            allow_exited and exited_before_disposal
        ):
            raise PluginError(
                "cleanup_failed",
                "Worker exited unsuccessfully",
                {"returncode": self.process.returncode},
            )

    async def force_stop(self):
        self.expected_exit = True
        await stop_group(self.pid)
        if self.process.returncode is None:
            await asyncio.wait_for(self.process.wait(), 5)
        await self.peer.close()
        await asyncio.wait_for(
            asyncio.gather(self.reader_task, self.log_task, return_exceptions=True), 5
        )


def group_exists(pid):
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # EPERM does not prove absence. Darwin can also return it while the
        # group's last descendants are zombies awaiting collection.
        return True


async def stop_group(pid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if group_exists(pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, sig)
            deadline = asyncio.get_running_loop().time() + 2
            while group_exists(pid) and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
    if group_exists(pid):
        raise PluginError(
            "cleanup_failed",
            "Process group did not exit after forced stop",
            {"pgid": pid},
        )


async def process_inventory():
    process = await asyncio.create_subprocess_exec(
        "ps",
        "-axo",
        "pid=,pgid=,command=",
        env=child_environment(),
        stdout=asyncio.subprocess.PIPE,
    )
    output, _ = await process.communicate()
    return {
        int(parts[0]): {"pgid": int(parts[1]), "command": parts[2]}
        for line in output.decode().splitlines()
        if len(parts := line.split(None, 2)) == 3
    }

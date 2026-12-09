"""Own a worker process, its protocol channel, stderr tail and actual exit."""

from __future__ import annotations

import asyncio
import os
from collections import deque

from toolframe_sdk import MAX_FRAME_BYTES, PluginError
from toolframe_sdk.rpc import RpcPeer

from ._platform import processes

group_exists = processes.group_exists
stop_group = processes.stop_group
process_inventory = processes.process_inventory


def child_environment():
    """Build/preflight environments exclude Core and telemetry credentials."""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHONPATH", "PYTHONHOME")
        and not key.startswith(("TOOLFRAME_CORE_", "TOOLFRAME_LOGGING_"))
        and not key.startswith("OTEL_")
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
    ):
        self.process = process
        self.expected_exit = False
        self.logs = deque(maxlen=200)
        self.log_callback = log_callback
        self.service_log = service_log
        self.framed_logs = False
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
        tracing=None,
        trace_attributes=None,
    ):
        environment = child_environment()
        if tracing:
            environment.update(
                tracing.child_environment(
                    (trace_attributes or {}).get("service.name", "toolframe.worker")
                )
            )
        process = await processes.spawn(
            str(python),
            "-I",
            "-X",
            "utf8",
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
        )
        return cls(
            process,
            handler,
            log_callback=log_callback,
            service_log=service_log,
            tracing=tracing,
            trace_attributes=trace_attributes,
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
        self.logs.append(tail)
        if self.log_callback:
            self.log_callback(tail)
        if self.service_log:
            self.service_log.worker_line(
                self.trace_attributes["toolframe.plugin.id"],
                self.trace_attributes["toolframe.plugin.generation"],
                "… " + line if truncated else line,
                self.framed_logs,
            )

    async def request(self, method, params=None, *, timeout=30):
        if method != "runtime.describe":
            return await self.peer.request(method, params, timeout=timeout)
        params = {**(params or {}), "logging": self.trace_attributes}
        if self.peer.tracing:
            params["tracing"] = self.trace_attributes
        if self.service_log:
            params["local_logging"] = {"debug": self.service_log.worker_debug}
        result = await self.peer.request(method, params, timeout=timeout)
        self.framed_logs = result.get("framed_logs") is True
        return result

    async def close(self, timeout=10, *, activated=True, allow_exited=False):
        # A crashed worker may be replaced only after its entire process group
        # is gone. A worker that fails during this disposal still fails cleanup.
        exited_before_disposal = self.process.returncode is not None
        self.expected_exit = True
        if self.process.returncode is None:
            if activated:
                await self.request("runtime.dispose", timeout=timeout)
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

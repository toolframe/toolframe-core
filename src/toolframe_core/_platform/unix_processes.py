"""POSIX process sessions and worker ownership inventory."""

import asyncio
import contextlib
import os
import signal
import subprocess

from toolframe_sdk import PluginError


async def spawn(*command, **kwargs):
    return await asyncio.create_subprocess_exec(
        *command, start_new_session=True, **kwargs
    )


def release_group(pid):
    """The operating system releases empty process groups."""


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
        "ps", "-axo", "pid=,pgid=,command=", stdout=asyncio.subprocess.PIPE
    )
    output, _ = await process.communicate()
    return {
        int(parts[0]): {"pgid": int(parts[1]), "command": parts[2]}
        for line in output.decode().splitlines()
        if len(parts := line.split(None, 2)) == 3
    }


def maintenance_commands():
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,pgid=,command="],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        rows = []
        seen = set()
        if result.returncode:
            raise PluginError(
                "maintenance_ownership_unproven", "Process inventory failed"
            )
        for line in result.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) != 3 or not all(part.isdigit() for part in parts[:2]):
                raise PluginError(
                    "maintenance_ownership_unproven", "Process inventory is incomplete"
                )
            pid, pgid = map(int, parts[:2])
            # Linux kernel threads can have PGID 0; retain their commands too.
            if pid < 1 or pgid < 0 or pid in seen:
                raise PluginError(
                    "maintenance_ownership_unproven", "Process inventory is invalid"
                )
            seen.add(pid)
            rows.append(parts[2])
        if not rows:
            raise PluginError(
                "maintenance_ownership_unproven", "Process inventory is unavailable"
            )
        return rows
    except OSError, subprocess.SubprocessError, UnicodeError:
        raise PluginError(
            "maintenance_ownership_unproven", "Cannot verify worker process ownership"
        )

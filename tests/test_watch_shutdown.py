"""Shutdown must reap just this host's in-flight watch build and descendants."""

import asyncio
import sys

from test_acceptance import until
from test_host import fixture_source
from test_watch_events import events, watching

from toolframe_core.packages import command
from toolframe_core.process import group_exists, stop_group
from toolframe_core.state import CoreState


async def test_close_cancels_an_isolated_build_and_reaps_its_process_group(
    tmp_path, monkeypatch
):
    marker = tmp_path / "build.pid"
    async with watching(tmp_path, enabled=False) as (host, _source, path):

        async def build(source, destination, *, watch):
            watch.progress("build")
            # The leader exits on SIGTERM. Its child closes the output pipe and
            # ignores SIGTERM, so waiting on the leader alone leaks the child.
            child = (
                "import os, pathlib, signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"pathlib.Path({str(marker)!r}).write_text(str(os.getpgrp())); "
                "time.sleep(45)"
            )
            await command(
                sys.executable,
                "-I",
                "-c",
                "import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable,'-I','-c',{child!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                "time.sleep(45)",
            )

        monkeypatch.setattr(host.packages, "_build", build)
        fixture_source(tmp_path, "alpha", version="building")
        await until(marker.exists)
        group = int(marker.read_text())
        assert group_exists(group)
        closing = asyncio.create_task(host.close())
        try:
            await asyncio.wait_for(asyncio.shield(closing), timeout=8)
            assert not group_exists(group)
        finally:
            await stop_group(group)
            await closing
        assert host.clean_shutdown
        assert host.watch.output.stream is None
        (result,) = events(path, "result")
        assert result["status"] == "cancelled" and result["phase"] == "build"
        assert result["active_candidate"] is None
        state = await CoreState.open(tmp_path)
        try:
            operation = await state.operation(result["operation_id"])
            assert operation["status"] == "cancelled"
        finally:
            await state.close()

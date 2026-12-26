"""Shutdown must reap just this host's in-flight watch build and descendants."""

import asyncio
import sys

from test_acceptance import until
from test_host import fixture_source, operate
from test_watch_events import events, watching
from toolframe_sdk import PluginError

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


async def test_factory_import_failure_reaps_worker_before_recovery(tmp_path):
    async with watching(tmp_path) as (host, source, path):
        previous = host.runtimes["alpha"]
        module = source / "fixture/__init__.py"
        pid_file = tmp_path / "factory.pid"
        (source / "fixture/service.py").write_text(
            "import os, pathlib\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "from .invalid import Example\n"
        )
        (source / "fixture/invalid.py").write_text("def invalid(:\n    pass\n")
        module.write_text(
            module.read_text().replace("fixture:Example", "fixture.service:Example")
        )
        await until(lambda: events(path, "result"), timeout=30)
        (failure,) = events(path, "result")
        assert failure["status"] == "failed_recovered"
        assert failure["diagnostic"]["location"] == {
            "plugin_id": "alpha",
            "file": "invalid.py",
            "line": 1,
        }
        recovered = host.runtimes["alpha"]
        assert recovered.admitted and recovered.generation != previous.generation
        assert failure["active_candidate"] == previous.candidate["id"]
        try:
            assert not group_exists(int(pid_file.read_text()))
            assert set(host.worker_owners) == {str(recovered.worker.pid)}
            assert await host.state.meta("worker_owners") == host.worker_owners
        finally:
            for pid in host.worker_owners.keys() - {str(recovered.worker.pid)}:
                await stop_group(int(pid))
    assert host.clean_shutdown and not host.worker_owners


async def test_dispose_error_after_activation_still_blocks_replacement(
    tmp_path, monkeypatch
):
    async with watching(tmp_path) as (host, _source, _path):
        worker = host.runtimes["alpha"].worker
        request = worker.request

        async def refuse_disposal(method, *args, **kwargs):
            if method == "runtime.dispose":
                raise PluginError("not_active", "Worker is not active")
            return await request(method, *args, **kwargs)

        monkeypatch.setattr(worker, "request", refuse_disposal)
        try:
            result = await operate(host, "reload", id="alpha")
            assert result["error"]["code"] == "cleanup_failed"
            assert str(worker.pid) in host.worker_owners
            assert group_exists(worker.pid)
        finally:
            await operate(host, "stop", id="alpha", force=True)
    assert host.clean_shutdown

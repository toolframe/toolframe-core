"""Observe real watch operations and compare terminal events with live workers."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from test_acceptance import install_storage, store_source, until
from test_host import fixture_source, operate
from test_watch import configure
from toolframe_sdk import digest

from toolframe_core import cli
from toolframe_core.config import PluginRequest
from toolframe_core.host import Host
from toolframe_core.packages import source_files


def events(path, event=None):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    return [row for row in rows if not event or row.get("event") == event]


@pytest.mark.parametrize(
    "output", ["alpha/loop.jsonl", "-", "toolframe.toml", "missing/events"]
)
def test_reject_invalid_event_destinations(tmp_path, monkeypatch, capsys, output):
    monkeypatch.chdir(tmp_path)
    fixture_source(tmp_path, "alpha")
    config = configure(tmp_path, alpha=PluginRequest(source="alpha"))
    original = config.path.read_bytes()
    assert cli.main(["serve", "--watch-all", "--watch-events", output]) == 2
    assert "--watch-events" in capsys.readouterr().err
    assert config.path.read_bytes() == original
    assert not (tmp_path / "alpha/loop.jsonl").exists()


def test_append_events_separately_from_foreground_output(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    fixture_source(tmp_path, "alpha")
    configure(
        tmp_path,
        alpha=PluginRequest(source="alpha"),
        remote=PluginRequest(source="https://example.org/plugin.whl?token=secret"),
    )
    path = tmp_path / "watch events.jsonl"

    async def main_loop(server):
        assert server.started

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    for _ in range(2):
        assert (
            cli.main(["--json", "serve", "--watch-all", "--watch-events", path.name])
            == 0
        )
    output = capsys.readouterr()
    assert "Watch alpha" in output.err and "skipped" in output.err
    assert "Enabled plugins" in output.out and "schema_version" not in output.out
    selected, skipped, new_selected, new_skipped = events(path)
    assert selected["host_run"] != new_selected["host_run"]
    assert new_skipped["host_run"] == new_selected["host_run"]
    assert selected["event"] == "watching" and selected["plugin_id"] == "alpha"
    assert skipped["event"] == "skipped" and skipped["plugin_id"] == "remote"
    assert skipped["diagnostic"]["message"]
    assert "secret" not in path.read_text() + output.err


@pytest.mark.parametrize(
    "name,original",
    [
        ("other.jsonl", b'{"settings":true}\n'),
        ("other.json", b'{"settings":true}\n'),
        ("empty.jsonl", b""),
        ("toolframe.lock", b""),
        (".toolframe/host.lock", b"12345"),
        ("metadata.jsonl", b'{"schema_version":1,"event":"result"}\n'),
    ],
)
def test_existing_unrelated_files_are_never_appended_or_replaced(
    tmp_path, monkeypatch, name, original
):
    monkeypatch.chdir(tmp_path)
    fixture_source(tmp_path, "alpha")
    configure(tmp_path, alpha=PluginRequest(source="alpha"))
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(original)

    async def main_loop(server):
        pytest.fail("Invalid output reached the listener")

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", main_loop)
    assert cli.main(["serve", "--watch-all", "--watch-events", name]) == 2
    assert path.read_bytes() == original


@asynccontextmanager
async def watching(tmp_path, *, enabled=True):
    source = fixture_source(tmp_path, "alpha")
    configure(tmp_path, alpha=PluginRequest(source="alpha", enabled=enabled))
    path = tmp_path / "events.jsonl"
    host = await Host.create(tmp_path)
    try:
        host.watch.configure("alpha", False, events=path)
        await host.start()
        yield host, source, path
    finally:
        await host.close()


async def test_coalesce_bursts_and_follow_edits_during_build(tmp_path, monkeypatch):
    async with watching(tmp_path) as (host, source, path):
        previous = host.runtimes["alpha"].generation
        build = host.packages._build
        captured = asyncio.Event()
        release = asyncio.Event()
        builds = []

        async def hold(source, *args, **kwargs):
            builds.append(source.name)
            captured.set()
            await release.wait()
            return await build(source, *args, **kwargs)

        monkeypatch.setattr(host.packages, "_build", hold)
        for version in ("draft", "saved"):
            fixture_source(tmp_path, "alpha", version=version)
        first = digest(source_files(source))
        await asyncio.wait_for(captured.wait(), 10)
        assert events(path, "progress") and not events(path, "result")
        assert host.runtimes["alpha"].generation == previous
        fixture_source(tmp_path, "alpha", version="newer")
        second = digest(source_files(source))
        release.set()
        await until(lambda: len(events(path, "result")) >= 2, timeout=45)
        (source / "build").mkdir()
        (source / "build/ignored.js").write_text("output")
        await asyncio.sleep(0.3)
        assert builds == [first, second]
        assert all(
            row["schema_version"] == 1 and row["host_run"] == host.host_run
            for row in events(path)
        )
        results = events(path, "result")
        assert [row["source_hash"] for row in results] == builds
        for result in results:
            assert result["action"] == "reload" and result["status"] == "succeeded"
            assert result["candidate"] == result["active_candidate"]
            assert result["generation"] and result["generation"] != previous
            previous = result["generation"]
            operation = result["operation_id"]
            assert (await host.state.operation(operation))["status"] == "succeeded"
            assert operation not in host.operations
            progress = [
                row
                for row in events(path, "progress")
                if row["operation_id"] == operation
            ]
            assert all(
                row["source_hash"] == result["source_hash"]
                and row["status"] == "running"
                for row in progress
            )
            phases = [row["phase"] for row in progress]
            assert phases[:4] == [
                "capture_validate",
                "build",
                "environment",
                "validate",
            ]
            assert phases[-1] == "publishing"
        assert results[-1]["generation"] == host.runtimes["alpha"].generation
        assert results[-1]["active_candidate"] == host.runtimes["alpha"].candidate["id"]
        assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
            "version": "newer"
        }


async def test_bad_source_and_missing_dependency_retain_old_version(tmp_path):
    async with watching(tmp_path) as (host, source, path):
        previous = host.runtimes["alpha"]
        module = source / "fixture/__init__.py"
        module.write_text("invalid syntax here\n")
        await until(lambda: events(path, "result"), timeout=30)
        (failure,) = events(path, "result")
        assert failure["status"] == "failed" and failure["phase"] == "validate"
        assert failure["active_candidate"] == previous.candidate["id"]
        assert failure["generation"] == previous.generation
        assert failure["diagnostic"]["location"]["file"].endswith("__init__.py")
        assert failure["diagnostic"]["location"]["line"] == 1
        await asyncio.sleep(0.3)
        assert len(events(path, "result")) == 1
        fixture_source(tmp_path, "alpha", dependency="absent")
        await until(lambda: len(events(path, "result")) == 2, timeout=30)
        assert (
            events(path, "result")[-1]["diagnostic"]["code"] == "dependency_unavailable"
        )
        assert host.runtimes["alpha"] is previous
        assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
            "version": "old"
        }
        fixture_source(tmp_path, "alpha", version="fixed")
        await until(lambda: len(events(path, "result")) == 3, timeout=30)
        assert events(path, "result")[-1]["status"] == "succeeded"
        assert host.runtimes["alpha"].generation != previous.generation


async def test_validate_only_when_disabled_and_stopped(tmp_path):
    async with watching(tmp_path, enabled=False) as (host, _source, path):
        fixture_source(tmp_path, "alpha", version="disabled")
        await until(lambda: events(path, "result"), timeout=30)
        assert not host.runtimes
        assert (await operate(host, "enable", id="alpha"))["status"] == "succeeded"
        assert (await operate(host, "stop", id="alpha"))["status"] == "succeeded"
        fixture_source(tmp_path, "alpha", version="stopped")
        await until(lambda: len(events(path, "result")) == 2, timeout=30)
        for row in events(path, "result"):
            assert row["action"] == "validate" and row["status"] == "succeeded"
            assert (
                row["candidate"]
                and row["active_candidate"] is row["generation"] is None
            )
        assert (await host.state.plugin("alpha"))["stopped"]
        assert not host.runtimes


async def test_existing_store_needs_explicit_plan_even_when_only_validating(tmp_path):
    configure(tmp_path)
    host = await Host.create(tmp_path)
    path = tmp_path / "events.jsonl"
    try:
        await host.start()
        await install_storage(host)
        source = store_source(tmp_path, "alpha")
        added = await operate(host, "add", id="alpha", source=str(source), enable=True)
        assert added["status"] == "succeeded", added
        host.watch.configure("alpha", False, events=path)
        previous = host.runtimes["alpha"]
        store_source(tmp_path, "alpha", revision=2)
        await until(lambda: events(path, "result"), timeout=30)
        assert host.runtimes["alpha"] is previous
        assert (await operate(host, "stop", id="alpha"))["status"] == "succeeded"
        with (source / "fixture/__init__.py").open("a") as file:
            file.write("\n# Saved again\n")
        await until(lambda: len(events(path, "result")) == 2, timeout=30)
        reload, validation = events(path, "result")
        assert (
            reload["action"] == "reload" and reload["generation"] == previous.generation
        )
        assert validation["action"] == "validate" and validation["generation"] is None
        for row in (reload, validation):
            assert row["status"] == "blocked"
            assert row["diagnostic"]["code"] == "migration_required"
            assert row["diagnostic"]["actions"][-1]["argv"] == [
                "toolframe",
                "--home",
                str(tmp_path),
                "migrate",
                "plan",
                "alpha",
                "--json",
            ]
        assert not await host.state.meta("migration/alpha")
        assert (await host.state.plugin("alpha"))["stopped"]
    finally:
        await host.close()


async def test_web_preparation_failure_reports_once_without_raw_build_output(
    tmp_path, monkeypatch, capsys
):
    from toolframe_sdk import PluginError

    from toolframe_core import authoring

    async with watching(tmp_path) as (host, source, path):
        original = host.runtimes["alpha"]
        calls = []

        async def fail(packages, captured, destination, *, project):
            assert captured != source and destination != source
            calls.append(captured.name)
            raise PluginError(
                "package_command_failed",
                "This line contains an environment value: private-sentinel (at line 2, column 7)",
                {"stderr": "private-sentinel", "env": {"key": "private-sentinel"}},
            )

        monkeypatch.setattr(authoring, "prepare_source", fail)
        (source / "web-assets.toml").write_text("schema_version = 1\nbad = [")
        await until(lambda: events(path, "result"), timeout=30)
        (failure,) = events(path, "result")
        assert failure["phase"] == "web_prepare" and failure["status"] == "failed"
        assert failure["diagnostic"]["location"] == {
            "plugin_id": "alpha",
            "file": "web-assets.toml",
            "line": 2,
            "column": 7,
        }
        assert calls == [failure["source_hash"]]
        assert host.runtimes["alpha"] is original
        operation = await host.state.operation(failure["operation_id"])
        assert (
            "private-sentinel"
            not in str(operation) + path.read_text() + capsys.readouterr().err
        )


async def test_failed_activation_reports_recovered_generation(tmp_path):
    async with watching(tmp_path) as (host, _source, path):
        previous = host.runtimes["alpha"]
        fixture_source(tmp_path, "alpha", broken=True)
        await until(lambda: events(path, "result"), timeout=30)
        (failure,) = events(path, "result")
        assert failure["status"] == "failed_recovered"
        assert (
            failure["generation"]
            == host.runtimes["alpha"].generation
            != previous.generation
        )
        assert (
            failure["candidate"]
            != failure["active_candidate"]
            == previous.candidate["id"]
        )


async def test_startup_capture_is_the_baseline_for_an_edit_before_first_build(
    tmp_path, monkeypatch
):
    fixture_source(tmp_path, "alpha")
    configure(tmp_path, alpha=PluginRequest(source="alpha", enabled=True))
    host = await Host.create(tmp_path)
    capture = host.packages.capture
    path = tmp_path / "events.jsonl"

    async def edit_then_capture(*args, **kwargs):
        fixture_source(tmp_path, "alpha", version="saved while starting")
        return await capture(*args, **kwargs)

    monkeypatch.setattr(host.packages, "capture", edit_then_capture)
    try:
        host.watch.configure("alpha", False, events=path)
        await host.start()
        assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
            "version": "saved while starting"
        }
        await asyncio.sleep(0.4)
        assert not events(path, "progress")
    finally:
        await host.close()


async def test_output_rejects_aliases_and_concurrent_writers_and_releases_lease(
    tmp_path,
):
    from toolframe_sdk import PluginError

    from toolframe_core.watch_events import WatchOutput

    fixture_source(tmp_path, "alpha")
    configure(tmp_path, alpha=PluginRequest(source="alpha"))
    host = await Host.create(tmp_path)
    path = tmp_path / "events.jsonl"
    second = WatchOutput(host)
    try:
        host.watch.configure("alpha", False, events=path)
        before = path.read_bytes()
        alias = tmp_path / "alias"
        alias.symlink_to(path)
        for name in (path, alias):
            with pytest.raises(PluginError, match="--watch-events"):
                second.open(name, ())
        alias.unlink()
        alias.hardlink_to(path)
        with pytest.raises(PluginError, match="--watch-events"):
            second.open(alias, ())
        alias.unlink()
        assert path.read_bytes() == before
    finally:
        await host.close()
        second.close()
    assert host.watch.output.stream is None
    second.open(path, ())
    second.close()


async def test_project_at_app_home_does_not_rebuild_its_own_lock(tmp_path):
    home = fixture_source(tmp_path, "alpha")
    configure(home, alpha=PluginRequest(source="path:.", enabled=True))
    path = tmp_path / "events.jsonl"
    host = await Host.create(home)
    try:
        host.watch.configure("alpha", False, events=path)
        await host.start()
        assert host.healthy_runtime("alpha")
        assert (home / "toolframe.lock").is_file()
        await asyncio.sleep(0.4)
        assert not events(path, "progress")
        # A different file with the same name is still part of the project.
        (home / "fixture/toolframe.lock").write_text("source data")
        await until(lambda: events(path, "result"), timeout=30)
        (success,) = events(path, "result")
        assert success["status"] == "succeeded"
        await asyncio.sleep(0.4)
        assert {row["operation_id"] for row in events(path, "progress")} == {
            success["operation_id"]
        }
    finally:
        await host.close()

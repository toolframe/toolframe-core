"""Exercise timeout diagnostics at the worker RPC and operation boundaries."""

# ruff: noqa: F811 -- shared pytest fixture imported from test_host.
import asyncio
import json

import httpx
import pytest
import tomlkit
from test_acceptance import apply_optional_provider, until
from test_cli import install_client
from test_host import fixture_source, host, operate  # noqa: F401
from test_watch_events import events, watching
from toolframe_sdk import PluginError

from toolframe_core import cli
from toolframe_core.api import create_app
from toolframe_core.config import atomic_write
from toolframe_core.process import WorkerProcess, group_exists, stop_group


def assert_timeout(error, plugin, phase, timeout, *, preflight=False):
    assert error["code"] == (
        "activation_timeout" if phase == "activation" else "health_timeout"
    )
    assert error["message"] and "private-sentinel" not in str(error)
    assert error["details"] == {
        "plugin_id": plugin,
        "phase": phase,
        "timeout_seconds": timeout,
        **({"preflight": True} if preflight else {}),
    }


@pytest.mark.parametrize("stage", ["activation", "prepared", "active"])
async def test_probe_timeout_reaches_operation_api_and_cli(
    host, tmp_path, monkeypatch, capsys, stage
):
    source = fixture_source(tmp_path, "alpha")
    host.composition.runtime.activation_timeout = 0.5
    atomic_write(host.config.path, tomlkit.dumps(host.composition.model_dump()))
    if stage == "activation":
        # Exercise the SDK timeout and Cordis setup/disposal path end to end.
        module = source / "fixture/__init__.py"
        module.write_text(
            module.read_text().replace(
                "        pass", "        await asyncio.sleep(30)"
            )
        )

    record = host.record
    request = WorkerProcess.request
    probes = []

    async def age_observation(runtime, state, **kwargs):
        await record(runtime, state, **kwargs)
        if state == stage:
            # Make the observation due before or during the admission writes.
            runtime.observed = 0

    async def observe(worker, method, params=None, *, timeout=30):
        if method in {"runtime.activate", "runtime.health"}:
            root = host.roots[params["context"]["root_id"]]
            probes.append((method, timeout, root.read_only))
            if method == "runtime.health":
                raise TimeoutError("private-sentinel")
        return await request(worker, method, params, timeout=timeout)

    monkeypatch.setattr(host, "record", age_observation)
    monkeypatch.setattr(WorkerProcess, "request", observe)
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "failed", result
    assert not host.roots and not host.runtimes and not host.worker_owners
    expected = [("runtime.activate", 0.5, True)]
    if stage != "activation":
        expected.append(("runtime.health", 0.5, True))
    assert probes == expected

    path = f"/_toolframe/v1/operations/{result['id']}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(create_app(host, manage_lifespan=False)),
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {host.token}"},
    ) as client:
        response = await client.get(path)
    assert response.status_code == 200
    phase = "activation" if stage == "activation" else "admission"
    assert_timeout(response.json()["error"], "alpha", phase, 0.5)

    def handler(request):
        assert request.method == "GET" and request.url.path == path
        return httpx.Response(200, json=response.json())

    install_client(monkeypatch, handler)
    assert (
        cli.main(
            ["--home", str(host.home), "operation", "status", result["id"], "--json"]
        )
        == 4
    )
    assert json.loads(capsys.readouterr().out)["error"] == response.json()["error"]


async def add_dependent_pair(host, tmp_path):
    for name, dependency in (("alpha", None), ("beta", "alpha")):
        source = fixture_source(tmp_path, name, dependency=dependency)
        result = await operate(host, "add", source=str(source), enable=True)
        assert result["status"] == "succeeded", result


async def test_periodic_timeout_is_visible_in_status_and_gates_dependents(
    host, tmp_path, monkeypatch
):
    await add_dependent_pair(host, tmp_path)
    worker = host.runtimes["alpha"].worker
    request = worker.request
    probes = []

    async def timeout_health(method, params=None, *, timeout=30):
        if method == "runtime.health":
            probes.append(timeout)
            raise TimeoutError("private-sentinel")
        return await request(method, params, timeout=timeout)

    monkeypatch.setattr(worker, "request", timeout_health)

    async def failed():
        return (await host.state.plugin("alpha"))["runtime"]["state"] == "failed" and (
            await host.state.plugin("beta")
        )["runtime"]["state"] == "blocked"

    await until(failed)
    rows = {row["id"]: row for row in (await host.status())["plugins"]}
    assert not rows["alpha"]["healthy"] and not rows["beta"]["healthy"]
    assert rows["beta"]["runtime"]["state"] == "blocked"
    health = rows["alpha"]["runtime"]["health"]
    assert health["runtime"] == "failed"
    assert_timeout({**health, "message": health["error"]}, "alpha", "periodic", 30)
    assert probes == [30]


@pytest.mark.parametrize("recovery_timeout", [False, True])
async def test_reload_keeps_candidate_and_recovery_timeout_causes(
    host, tmp_path, monkeypatch, recovery_timeout
):
    await add_dependent_pair(host, tmp_path)
    record, request = host.record, WorkerProcess.request
    attempts = []

    async def age_candidate(runtime, state, **kwargs):
        await record(runtime, state, **kwargs)
        if state == "prepared" and runtime.name == "beta" and not attempts:
            runtime.observed = 0

    async def fail_probe(worker, method, params=None, *, timeout=30):
        if method in {"runtime.activate", "runtime.health"}:
            name = host.roots[params["context"]["root_id"]].owner
            if name in host.gated and (
                method == "runtime.health" or (attempts and recovery_timeout)
            ):
                attempts.append((method, name))
                raise TimeoutError("private-sentinel")
        return await request(worker, method, params, timeout=timeout)

    monkeypatch.setattr(host, "record", age_candidate)
    monkeypatch.setattr(WorkerProcess, "request", fail_probe)
    result = await operate(host, "reload", id="alpha")
    error = result["error"]
    assert "private-sentinel" not in str(error)
    assert_timeout(error["details"]["cause"], "beta", "admission", 30)
    if recovery_timeout:
        assert result["status"] == "failed" and error["code"] == "recovery_failed"
        assert_timeout(error["details"]["recovery_cause"], "alpha", "activation", 30)
        assert attempts == [("runtime.health", "beta"), ("runtime.activate", "alpha")]
        assert not any(rt.admitted for rt in host.runtimes.values())
    else:
        assert result["status"] == error["code"] == "failed_recovered"
        assert error["details"]["affected"] == ["alpha", "beta"]
        assert attempts == [("runtime.health", "beta")]
        assert all(host.healthy_runtime(name) for name in ("alpha", "beta"))
    assert not host.roots


async def test_only_probe_rpc_timeouts_are_classified(host, tmp_path, monkeypatch):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    runtime = host.runtimes["alpha"]
    host.gated.add(runtime.name)
    runtime.admitted = False

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    async def timed_out(*args, **kwargs):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(runtime.worker, "request", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await host.probe(runtime)
        patch.setattr(runtime.worker, "request", timed_out)
        with pytest.raises(TimeoutError):
            await host.probe(runtime, "runtime.invoke")
        with pytest.raises(PluginError) as resume:
            await host._resume(["alpha"])
        assert resume.value.code == "resume_failed"

    end_root = host.end_root

    async def cleanup_timeout(root):
        await end_root(root)
        raise TimeoutError

    monkeypatch.setattr(host, "end_root", cleanup_timeout)
    with pytest.raises(TimeoutError):
        await host.probe(runtime)
    assert not host.roots


@pytest.mark.parametrize("spoof", [False, True])
async def test_watched_reload_keeps_only_host_timeout_causes(tmp_path, spoof):
    async with watching(tmp_path) as (host, source, path):
        host.composition.runtime.activation_timeout = 0.5
        atomic_write(host.config.path, tomlkit.dumps(host.composition.model_dump()))
        module = source / "fixture/__init__.py"
        body = (
            "from toolframe_sdk import PluginError\n"
            "        raise PluginError('activation_timeout', 'private-sentinel', "
            "{'phase':'activation','timeout_seconds':1,'payload':'private-sentinel'})"
            if spoof
            else "await asyncio.sleep(30)"
        )
        module.write_text(module.read_text().replace("        pass", f"        {body}"))
        await until(lambda: events(path, "result"), timeout=30)
        (failure,) = events(path, "result")
        assert failure["status"] == "failed_recovered"
        operation = await host.state.operation(failure["operation_id"])
        assert "private-sentinel" not in str(operation) + path.read_text()
        if spoof:
            assert "cause" not in operation["error"]["details"]
            return
        cause = operation["error"]["details"]["cause"]
        assert_timeout(cause, "alpha", "activation", 0.5)
        assert failure["diagnostic"]["location"]["cause"] == cause


async def test_provider_preflight_activation_keeps_its_own_rpc_timeout(
    host, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    worker = SimpleNamespace(
        request=AsyncMock(side_effect=[{}, TimeoutError("private-sentinel")]),
        close=AsyncMock(),
    )
    monkeypatch.setattr(WorkerProcess, "start", AsyncMock(return_value=worker))
    host.composition.runtime.activation_timeout = 0.5
    with pytest.raises(PluginError) as caught:
        await host.prepare_provider(
            {
                "plugin_id": "gateway",
                "environment": {"python": "python"},
                "entrypoint": "gateway:plugin",
                "config": {"payload": "private-sentinel"},
            },
            [],
        )
    assert_timeout(caught.value.as_dict(), "gateway", "activation", 30, preflight=True)
    worker.close.assert_awaited_once_with(activated=False)


@pytest.mark.parametrize("stage", ["preflight", "activation"])
async def test_optional_provider_timeout_keeps_business_and_status(
    host, tmp_path, monkeypatch, stage
):
    request = WorkerProcess.request

    async def timeout_provider(worker, method, params=None, *, timeout=30):
        if method == "runtime.activate":
            if stage == "preflight" and params["generation"] == "preflight":
                raise TimeoutError("private-sentinel")
            if stage == "activation" and params.get("context", {}).get("chain") == [
                "presentation"
            ]:
                raise TimeoutError("private-sentinel")
        return await request(worker, method, params, timeout=timeout)

    monkeypatch.setattr(WorkerProcess, "request", timeout_provider)
    result = await apply_optional_provider(host, tmp_path)
    assert result["error"]["code"] == "optional_provider_failed", result
    status = await host.status()
    assert "private-sentinel" not in str(status)
    provider = next(row for row in status["plugins"] if row["id"] == "presentation")
    health = provider["runtime"]["health"]
    assert health["runtime"] == "failed"
    assert_timeout(
        {**health, "message": health["error"]},
        "presentation",
        "activation",
        30,
        preflight=stage == "preflight",
    )
    assert result["error"]["details"] == {"presentation": health["error"]}
    assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
        "version": "old"
    }
    assert status["application"] == "degraded"


def probe_source(tmp_path, statement, *, first=False):
    source = fixture_source(tmp_path, "alpha")
    module = source / "fixture/__init__.py"
    module.write_text(
        "from toolframe_sdk import PluginError\n"
        + module.read_text()
        + f"""
    async def health(self):
        if not {first!r} and not getattr(self, "started", False):
            self.started = True
            return {{"runtime": "ready"}}
        {statement}
"""
    )
    return source


@pytest.mark.parametrize(
    "stage,claimed",
    [
        ("activation", "activation_timeout"),
        ("admission", "health_timeout"),
        ("periodic", "activation_timeout"),
        ("preflight", "health_timeout"),
    ],
)
async def test_worker_cannot_raise_a_core_probe_timeout(host, tmp_path, stage, claimed):
    activation = stage in {"activation", "preflight"}
    source = probe_source(
        tmp_path,
        f"raise PluginError({claimed!r}, 'private-sentinel', "
        "{'plugin_id':'beta','timeout_seconds':99,'phase':'admission','preflight':True})",
        first=activation,
    )
    if stage == "admission":
        host.composition.runtime.health_ttl = host.composition.runtime.health_interval
        atomic_write(host.config.path, tomlkit.dumps(host.composition.model_dump()))
    result = await operate(host, "add", source=str(source), enable=stage != "preflight")
    if stage == "preflight":
        candidate = await host.state.candidate(result["result"]["candidate"])
        with pytest.raises(PluginError) as caught:
            await host.prepare_provider(candidate, [])
        error = caught.value.as_dict()
    elif stage == "periodic":
        assert result["status"] == "succeeded"
        await until(lambda: not host.runtimes["alpha"].admitted)
        health = host.runtimes["alpha"].health
        assert health["runtime"] == "failed"
        error = {**health, "message": health["error"]}
    else:
        assert result["status"] == "failed"
        error = result["error"]
    assert error["code"] == ("activation_failed" if activation else "health_failed")
    assert error["message"] and "private-sentinel" not in str(error)
    assert error["details"] == {"plugin_id": "alpha"}
    assert "private-sentinel" not in str(await host.status())


@pytest.mark.parametrize("reply", ["ready", "not_ready", "health_failed"])
async def test_worker_health_cannot_publish_timeout_diagnostics(host, tmp_path, reply):
    report = {
        "runtime": "ready",
        "business": "ready" if reply == "ready" else "not_ready",
        "capabilities": ["example-v1"],
        "code": "activation_timeout" if reply == "ready" else "health_timeout",
        "details": {"plugin_id": "beta", "phase": "periodic", "timeout_seconds": 99},
    }
    source = probe_source(
        tmp_path,
        f"raise PluginError('health_failed', 'Busy', {report!r})"
        if reply == "health_failed"
        else f"return {report!r}",
        first=reply == "ready",
    )
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "succeeded", result
    if reply != "ready":

        async def failed():
            return (await host.state.plugin("alpha"))["runtime"]["state"] == "failed"

        await until(failed)
    (row,) = (await host.status())["plugins"]
    health = row["runtime"]["health"]
    assert row["healthy"] == (reply == "ready")
    assert health["runtime"] == "ready" and health["business"] == report["business"]
    assert health["capabilities"] == report["capabilities"]
    assert "code" not in health and "details" not in health


async def test_unrelated_health_and_business_errors_keep_their_contract(host, tmp_path):
    report = {"runtime": "ready", "code": "cache_warming", "details": {"count": 2}}
    source = probe_source(tmp_path, f"return {report!r}", first=True)
    module = source / "fixture/__init__.py"
    module.write_text(
        module.read_text().replace(
            "return {'version': 'old'}",
            "raise PluginError('health_timeout', 'Custom error', {'domain': 'example'})",
        )
    )
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "succeeded"
    assert host.runtimes["alpha"].health == report
    with pytest.raises(PluginError) as caught:
        await host.call_service("alpha", "alpha.service", "echo", {})
    assert caught.value.as_dict() == {
        "code": "health_timeout",
        "message": "Custom error",
        "details": {"domain": "example"},
    }


def failing_disposal_source(tmp_path, stage):
    source = fixture_source(tmp_path, "alpha")
    module = source / "fixture/__init__.py"
    fail = "await asyncio.sleep(30)"
    if stage == "spoof":
        fail = "raise PluginError('activation_timeout', 'private-sentinel', {'plugin_id': 'beta'})"
    if stage == "optional":
        module.write_text(
            module.read_text().replace(
                "id='alpha',", "id='alpha',kind='provider',provider_kind='llms',"
            )
        )
    if stage == "admission":
        fail = """self.probed = False

    async def health(self):
        if self.broken:
            if self.probed:
                await asyncio.sleep(30)
            self.probed = True
        return {"runtime": "ready"}"""
    module.write_text(
        "import os\nfrom pathlib import Path\nfrom toolframe_sdk import PluginError\n"
        + module.read_text().replace(
            "        pass",
            f"""        self.broken = self.context.generation != "preflight" and Path({str(tmp_path / "fail")!r}).exists()
        if self.broken:
            with Path({str(tmp_path / "pids")!r}).open("a") as pids:
                print(os.getpid(), file=pids)
            {fail}

    async def dispose(self):
        if self.broken:
            raise RuntimeError("private-sentinel")""",
        )
    )
    return source


@pytest.mark.parametrize(
    "stage", ["startup", "reload", "recovery", "spoof", "optional", "admission"]
)
async def test_failed_setup_cleanup_blocks_replacement_until_explicit_stop(
    host, tmp_path, stage
):
    host.composition.runtime.activation_timeout = 0.5
    if stage in {"admission", "recovery"}:
        host.composition.runtime.health_ttl = host.composition.runtime.health_interval
    atomic_write(host.config.path, tomlkit.dumps(host.composition.model_dump()))
    startup = stage in {"startup", "optional"}
    if startup or stage == "recovery":
        source = failing_disposal_source(tmp_path, stage)
    if stage == "recovery":
        result = await operate(host, "add", source=str(source), enable=True)
        assert result["status"] == "succeeded", result
        # The candidate times out at admission and exits. The old snapshot then fails cleanup.
        probe_source(tmp_path, "await asyncio.sleep(30)")
    elif not startup:
        await add_dependent_pair(host, tmp_path)
        failing_disposal_source(tmp_path, stage)

    (tmp_path / "fail").touch()
    pids = tmp_path / "pids"
    try:
        result = (
            await operate(host, "add", source=str(source), enable=True)
            if startup
            else await operate(host, "reload", id="alpha")
        )
        error = result["error"]
        assert result["status"] == "failed" and error["code"] == "cleanup_failed", (
            result
        )
        assert "private-sentinel" not in str(error)
        assert error["details"]["plugin_id"] == "alpha"
        if stage == "spoof":
            assert "cause" not in error["details"]
        else:
            phase = "admission" if stage in {"admission", "recovery"} else "activation"
            assert_timeout(error["details"]["cause"], "alpha", phase, 0.5)
        if stage == "recovery":
            assert_timeout(
                error["details"]["recovery_cause"], "alpha", "activation", 0.5
            )
        pid = int(pids.read_text())
        assert host.runtimes["alpha"].worker.pid == pid
        assert "alpha" in host.cleanup_blocked and "alpha" in host.gated
        assert (await host.state.plugin("alpha"))["runtime"][
            "state"
        ] == "cleanup_failed"
        # A healthy candidate must not start while the old process group survives.
        (tmp_path / "fail").unlink()
        for action, params in (
            ("reload", {"id": "alpha"}),
            ("apply", {}),
            ("remove", {"id": "alpha"}),
        ):
            retry = await operate(host, action, **params)
            assert retry["error"]["code"] == "cleanup_failed", retry
            assert group_exists(pid) and set(host.worker_owners) == {str(pid)}
            assert await host.state.meta("worker_owners") == host.worker_owners
            assert host.runtimes["alpha"].worker.pid == pid
            assert not any(runtime.admitted for runtime in host.runtimes.values())
            target = "alpha" if startup or stage == "recovery" else "beta"
            with pytest.raises(PluginError) as blocked:
                await host.call_service(target, f"{target}.service", "echo", {})
            assert blocked.value.code == "plugin_reloading"
    finally:
        stopped = await operate(host, "stop", id="alpha", force=True)
        # Reap a lost candidate even when a regression overwrites its runtime.
        for leaked in list(host.worker_owners):
            await stop_group(int(leaked))
    assert stopped["status"] == "succeeded", stopped
    assert not group_exists(pid) and not host.worker_owners and not host.cleanup_blocked
    assert not await host.state.meta("worker_owners")
    fixture_source(tmp_path, "alpha", version="repaired")
    repaired = await operate(host, "reload", id="alpha")
    assert repaired["status"] == "succeeded", repaired
    assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
        "version": "repaired"
    }
    if stage == "reload":
        resumed = await operate(host, "apply")
        assert resumed["status"] == "succeeded", resumed
        assert await host.call_service("beta", "beta.service", "echo", {}) == {
            "version": "repaired"
        }
    await host.close()
    assert host.clean_shutdown and not host.worker_owners


@pytest.mark.parametrize("probe", ["runtime.activate", "runtime.health"])
async def test_probe_timeout_does_not_mask_disposal_cancellation(
    host, tmp_path, monkeypatch, probe
):
    source = fixture_source(tmp_path, "alpha")
    host.composition.runtime.health_ttl = host.composition.runtime.health_interval
    atomic_write(host.config.path, tomlkit.dumps(host.composition.model_dump()))
    request = WorkerProcess.request

    async def cancel_disposal(worker, method, *args, **kwargs):
        if method == probe:
            raise TimeoutError("private-sentinel")
        if method == "runtime.dispose":
            raise asyncio.CancelledError
        return await request(worker, method, *args, **kwargs)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(WorkerProcess, "request", cancel_disposal)
            with pytest.raises(BaseExceptionGroup) as caught:
                await operate(host, "add", source=str(source), enable=True)
        assert caught.value.subgroup(asyncio.CancelledError)
        pid = host.runtimes["alpha"].worker.pid
        assert group_exists(pid) and not host.runtimes["alpha"].admitted
        assert "alpha" in host.gated and str(pid) in host.worker_owners
    finally:
        stopped = await operate(host, "stop", id="alpha", force=True)
    assert stopped["status"] == "succeeded" and not group_exists(pid)

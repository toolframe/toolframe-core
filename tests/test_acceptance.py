"""Failures are exercised across real immutable wheels and worker processes."""

# ruff: noqa: F811 -- shared pytest fixture imported from test_host.
import asyncio
import sqlite3

import httpx
import pytest
import tomlkit
from dependencies import source as dependency_source
from dependencies import wheelhouse
from test_host import fixture_source, host, operate  # noqa: F401
from toolframe_sdk import PluginError

from toolframe_core.api import create_app
from toolframe_core.config import atomic_write


async def until(predicate, timeout=12):
    import inspect

    async with asyncio.timeout(timeout):
        while True:
            value = predicate()
            if await value if inspect.isawaitable(value) else value:
                return
            await asyncio.sleep(0.05)


def store_source(directory, name, *, revision=1, broken=False):
    source = fixture_source(directory, name)
    extra = (
        ', Migration(revision="v2", parent="v1", sql="ALTER TABLE records ADD COLUMN version INTEGER NOT NULL DEFAULT 1;")'
        if revision == 2
        else ""
    )
    (source / "fixture/__init__.py").write_text(f"""import asyncio
from toolframe_sdk import AuthorizationSpec, ScopeSpec, Plugin, PluginDefinition, ServiceSpec, MethodSpec, Requirement, StoreSchema, Migration
plugin=PluginDefinition(authorization=AuthorizationSpec(), id={name!r},factory='fixture:Example',
requires={{'sql':Requirement(service='toolframe.sql')}},
services={{{name + ".service"!r}:ServiceSpec(methods={{'read':MethodSpec(audience="internal", read_only=True),'write':MethodSpec(audience="internal", )}})}},
store=StoreSchema(revision='v{revision}',migrations=(Migration(revision='v1',sql='CREATE TABLE records(id INTEGER PRIMARY KEY, label TEXT NOT NULL);'){extra},)))
class Example(Plugin):
    async def activate(self):
        {"raise RuntimeError('candidate failed after migration')" if broken else "pass"}
    async def health(self):
        await self.context.sql().query('SELECT count(*) FROM records')
        return {{'runtime':'ready'}}
    async def invoke(self, service, method, params):
        storage=self.context.sql()
        if method=='read': return await storage.query('SELECT * FROM records ORDER BY id')
        async with storage.transaction(mutation_id=params.get('mutation_id')) as tx:
            await tx.execute('INSERT INTO records(label) VALUES (?)',[params['label']])
            await asyncio.sleep(params.get('delay',0))
        return {{'written':True}}
""")
    return source


async def install_storage(host):
    source = dependency_source("toolframe-sql-sqlite")
    result = await operate(
        host, "add", source=str(source), id="sql-sqlite", enable=True
    )
    assert result["status"] == "succeeded", result


async def test_reviewed_plan_is_immutable_and_rejects_stale_runtime(host, tmp_path):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    old = host.runtimes["alpha"].generation
    fixture_source(tmp_path, "alpha", version="staged")
    updated = await operate(host, "update", id="alpha")
    assert updated["status"] == "succeeded"
    assert host.runtimes["alpha"].generation == old
    planned = await host.wait_operation(
        (await host.submit("plan", {"action": "reload", "id": "alpha"}))["id"]
    )
    assert planned["status"] == "succeeded", planned
    plan = planned["result"]
    assert plan["affected"] == ["alpha"]
    fixture_source(tmp_path, "alpha", version="after-plan")
    result = await operate(host, "reload", id="alpha", plan_id=plan["plan_id"])
    assert result["status"] == "succeeded", result
    assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
        "version": "staged"
    }
    stale = await operate(host, "reload", id="alpha", plan_id=plan["plan_id"])
    assert stale["error"]["code"] == "stale_plan"


async def test_default_validation_checks_resources_and_reports_activation_blockers(
    host, tmp_path
):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    old = host.runtimes["alpha"].generation
    module = source / "fixture/__init__.py"
    module.write_text(
        module.read_text()
        + "\nfrom toolframe_sdk import Resource\nplugin=plugin.model_copy(update={'resources':(Resource(id='bad',kind='mcp.tool',data={'service':'undeclared','method':'read'}),)})\n"
    )
    invalid = await operate(host, "validate", id="alpha")
    assert invalid["error"]["code"] == "resource_target_invalid", invalid
    candidate = (await host.status())["plugins"][0]["candidate_status"]
    assert candidate["validation"]["preflight"] == "failed"
    assert candidate["validation"]["stages"]["dependency_graph"]["status"] == "failed"
    assert host.runtimes["alpha"].generation == old
    assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
        "version": "old"
    }
    fixture_source(tmp_path, "alpha", dependency="beta")
    blocked = await operate(host, "validate", id="alpha")
    assert blocked["status"] == "succeeded", blocked
    validation = blocked["result"]["validation"]
    assert validation["preflight"] == "passed" and not validation["ready_to_activate"]
    assert validation["blockers"] == {"alpha": ["beta.service"]}
    assert host.runtimes["alpha"].generation == old


async def test_managed_storage_isolation_transaction_drain_scratch_and_retention(
    host, tmp_path
):
    await install_storage(host)
    for name in ("alpha", "beta"):
        source = store_source(tmp_path, name)
        result = await operate(host, "add", source=str(source), enable=True)
        assert result["status"] == "succeeded", result
    old = host.runtimes["alpha"].generation
    call = asyncio.create_task(
        host.call_service(
            "alpha", "alpha.service", "write", {"label": "retained", "delay": 1}
        )
    )
    await until(lambda: bool(host.roots))
    reload = asyncio.create_task(operate(host, "reload", id="alpha"))
    assert await call == {"written": True}
    assert (await reload)["status"] == "succeeded"
    assert host.runtimes["alpha"].generation != old
    assert await host.call_service("beta", "beta.service", "read", {}) == []
    before = {name: runtime.generation for name, runtime in host.runtimes.items()}
    validated = await operate(host, "validate", id="alpha", runtime=True)
    assert validated["status"] == "succeeded", validated
    assert validated["result"]["validation"]["runtime"] == "passed_scratch"
    assert before == {
        name: runtime.generation for name, runtime in host.runtimes.items()
    }
    assert (await operate(host, "remove", id="alpha"))["status"] == "succeeded"
    assert (host.home / "data/plugins/alpha/data.sqlite").is_file()
    assert (await operate(host, "add", source=str(tmp_path / "alpha"), enable=True))[
        "status"
    ] == "succeeded"
    assert await host.call_service("alpha", "alpha.service", "read", {}) == [
        {"id": 1, "label": "retained"}
    ]


async def test_migration_requires_review_and_lost_commit_ack_never_restarts_old_code(
    host, tmp_path, monkeypatch
):
    await install_storage(host)
    source = store_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    await host.call_service("alpha", "alpha.service", "write", {"label": "survives"})
    original_generation = host.runtimes["alpha"].generation
    store_source(tmp_path, "alpha", revision=2)
    reload = await operate(host, "reload", id="alpha")
    assert reload["error"]["code"] == "migration_required", reload
    assert host.runtimes["alpha"].generation == original_generation
    plan = await operate(host, "migrate-plan", id="alpha")
    assert plan["status"] == "succeeded", plan
    real_admin = host.admin

    async def lost_ack(storage, method, params):
        result = await real_admin(storage, method, params)
        if method == "apply":
            raise PluginError("rpc_timeout", "Commit reply was lost")
        return result

    monkeypatch.setattr(host, "admin", lost_ack)
    applied = await operate(
        host, "migrate-apply", id="alpha", plan_id=plan["result"]["plan_id"]
    )
    assert applied["error"]["code"] == "forward_repair_required", applied
    assert "alpha" not in host.runtimes
    assert (await host.status())["forward_repair"]
    monkeypatch.setattr(host, "admin", real_admin)
    info = await host.admin(host.runtimes["sql-sqlite"], "inspect", {"owner": "alpha"})
    assert info["revision"] == "v2"
    backups = list((host.home / "data/plugins/alpha/backups").glob("*.sqlite"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("SELECT label FROM records").fetchone()[0] == "survives"
    repaired = await operate(host, "reload", id="alpha")
    assert repaired["status"] == "succeeded", repaired
    assert await host.call_service("alpha", "alpha.service", "read", {}) == [
        {"id": 1, "label": "survives", "version": 1}
    ]
    assert (await host.status())["forward_repair"] is None


async def apply_optional_provider(host, tmp_path, *, broken=False):
    for name in ("alpha", "presentation"):
        source = fixture_source(
            tmp_path, name, broken=name == "presentation" and broken
        )
        if name == "presentation":
            file = source / "fixture/__init__.py"
            file.write_text(
                file.read_text().replace(
                    "id='presentation',",
                    "id='presentation',kind='provider',provider_kind='llms',",
                )
            )
        assert (await operate(host, "add", source=str(source)))["status"] == "succeeded"
    composition = host.composition.model_copy(deep=True)
    for request in composition.plugins.values():
        request.enabled = True
    atomic_write(host.config.path, tomlkit.dumps(composition.model_dump()))
    return await operate(host, "apply")


async def test_optional_provider_failure_keeps_business_running(host, tmp_path):
    result = await apply_optional_provider(host, tmp_path, broken=True)
    assert result["error"]["code"] == "optional_provider_failed", result
    assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
        "version": "old"
    }
    assert (await host.status())["application"] == "degraded"


@pytest.mark.parametrize("new_failure", [False, True])
async def test_catalog_publication_consumes_only_observed_health_changes(
    host, tmp_path, monkeypatch, new_failure
):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    publications = []
    observations = []
    original_write = host.state.set_meta
    original_probe = host.probe

    async def write_meta(key, value):
        if key == "catalog":
            publications.append(value["epoch"])
            if new_failure and len(publications) == 1:
                # A distinct failure arrives while the selected snapshot is sent.
                host.health_publication_pending = True
        return await original_write(key, value)

    async def probe(runtime, *args, **kwargs):
        result = await original_probe(runtime, *args, **kwargs)
        observations.append(runtime.observed)
        return result

    monkeypatch.setattr(host.state, "set_meta", write_meta)
    monkeypatch.setattr(host, "probe", probe)
    async with host.mutation:
        host.health_publication_pending = True
        if not new_failure:
            # A completed lifecycle publication already includes the old failure.
            await host.publish()
    # Observe complete health cycles rather than guessing when a timer will fire.
    await until(lambda: len(observations) >= 3)
    assert len(publications) == (2 if new_failure else 1)
    assert host.epoch == publications[-1]
    assert not host.health_publication_pending


async def test_business_health_and_expiry_are_separate_from_core_and_optional_readiness(
    host, tmp_path, monkeypatch
):
    import time

    source = fixture_source(tmp_path, "alpha")
    module = source / "fixture/__init__.py"
    module.write_text(
        module.read_text().replace(
            "        await asyncio.sleep",
            "        self.unhealthy = params.get('unhealthy', False)\n        await asyncio.sleep",
        )
        + "\n    async def health(self):\n        return {'runtime':'ready', 'business':'failed' if getattr(self,'unhealthy',False) else 'ready'}\n"
    )
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(create_app(host, manage_lifespan=False)),
        base_url="http://127.0.0.1:9876",
        headers={"Authorization": f"Bearer {host.token}"},
    ) as client:
        probe_started = asyncio.Event()
        resume_probe = asyncio.Event()
        original_probe = host.probe

        async def paused_probe(runtime, *, phase):
            probe_started.set()
            await resume_probe.wait()
            return await original_probe(runtime, phase=phase)

        # Health probes intentionally continue while the mutation lock is held.
        # Pause an actual probe so it cannot refresh the expired observation
        # while status() awaits the state store.
        with monkeypatch.context() as patch:
            patch.setattr(host, "probe", paused_probe)
            try:
                await asyncio.wait_for(probe_started.wait(), timeout=12)
                async with host.mutation:
                    host.runtimes["alpha"].observed = 0
                    stale = await host.status()
                    assert stale["ready"] and stale["degraded"]
                    assert not stale["plugins"][0]["healthy"]
                    with pytest.raises(PluginError, match="unavailable"):
                        host.begin_root("alpha")
                    host.runtimes["alpha"].observed = time.time()
            finally:
                resume_probe.set()
        before = host.runtimes["alpha"].observed
        host.composition.runtime.health_ttl = 0.4
        async with host.mutation:
            await asyncio.sleep(0.8)
            assert host.runtimes["alpha"].observed > before
            assert host.healthy_runtime("alpha")
            assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
                "version": "old"
            }
        await host.call_service("alpha", "alpha.service", "echo", {"unhealthy": True})
        await until(lambda: not host.runtimes["alpha"].admitted)
        report = (await client.get("/_toolframe/v1/status")).json()
        assert report["report_schema"] == 1
        assert report["ready"] and report["degraded"]
        assert report["plugins"][0]["runtime"]["health"]["business"] == "failed"
        assert report["plugins"][0]["runtime"]["health"]["runtime"] == "ready"
        composition = host.composition.model_copy(deep=True)
        composition.required_capabilities = ["service:alpha.service"]
        atomic_write(host.config.path, tomlkit.dumps(composition.model_dump()))
        (await host.refresh())
        required = await client.get("/_toolframe/v1/readiness")
        assert required.status_code == 503
        assert required.json()["missing_required"] == ["service:alpha.service"]
        assert (await client.get("/healthz")).status_code == 200


async def test_watch_debounces_and_never_enables_disabled_or_manually_stopped_plugin(
    host, tmp_path
):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source)))["status"] == "succeeded"
    composition = host.composition.model_copy(deep=True)
    composition.plugins["alpha"].watch = True
    composition.runtime.watch_debounce_ms = 50
    atomic_write(host.config.path, tomlkit.dumps(composition.model_dump()))
    (await host.refresh())
    await asyncio.sleep(0.2)
    old = (await host.state.plugin("alpha"))["last_candidate"]
    fixture_source(tmp_path, "alpha", version="second")

    async def candidate_changed():
        return (await host.state.plugin("alpha"))["last_candidate"] != old

    await until(candidate_changed)
    assert not host.runtimes
    assert (await operate(host, "enable", id="alpha"))["status"] == "succeeded"
    assert (await operate(host, "stop", id="alpha", force=True))[
        "status"
    ] == "succeeded"
    old = (await host.state.plugin("alpha"))["last_candidate"]
    fixture_source(tmp_path, "alpha", version="third")

    async def candidate_changed():
        return (await host.state.plugin("alpha"))["last_candidate"] != old

    await until(candidate_changed)
    assert not host.runtimes and (await host.state.plugin("alpha"))["stopped"]


async def test_api_rejects_invalid_requests_and_reports_conflicts(host):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(create_app(host, manage_lifespan=False)),
        base_url="http://127.0.0.1:9876",
        headers={"Authorization": f"Bearer {host.token}"},
    ) as client:
        assert (
            await client.post("/_toolframe/v1/operations", json={})
        ).status_code == 422
        assert (
            await client.post("/_toolframe/v1/operations", json={"action": "add"})
        ).status_code == 422
        assert (
            await client.post(
                "/_toolframe/v1/operations",
                json={"action": "apply", "params": {"expected_revision": "stale"}},
            )
        ).status_code == 409
        exported = await client.get("/_toolframe/v1/composition")
        assert exported.json()["toml"] == host.config.path.read_text()
        request = {
            "action": "apply",
            "params": {"expected_revision": host.config.revision},
        }
        headers = {"Idempotency-Key": "apply-once"}
        first = await client.post(
            "/_toolframe/v1/operations", json=request, headers=headers
        )
        assert first.status_code == 202
        await host.wait_operation(first.json()["id"])
        composition = host.composition.model_copy(deep=True)
        composition.application.name = "Edited after completed operation"
        atomic_write(host.config.path, tomlkit.dumps(composition.model_dump()))
        retried = await client.post(
            "/_toolframe/v1/operations", json=request, headers=headers
        )
        assert retried.status_code == 202
        assert retried.json()["id"] == first.json()["id"]
        request["params"]["watch"] = True
        conflict = await client.post(
            "/_toolframe/v1/operations", json=request, headers=headers
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"


async def test_descendant_survivor_blocks_replacement_until_explicit_force(
    host, tmp_path
):
    from toolframe_core.process import group_exists

    source = fixture_source(tmp_path, "alpha")
    file = source / "fixture/__init__.py"
    file.write_text(
        file.read_text().replace(
            "        pass",
            "        import subprocess,sys\n        self.child = subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)",
        )
    )
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    old = host.runtimes["alpha"]
    result = await operate(host, "reload", id="alpha")
    assert result["error"]["code"] == "cleanup_failed", result
    assert host.runtimes["alpha"] is old and not old.admitted
    assert group_exists(old.worker.pid)
    forced = await operate(host, "stop", id="alpha", force=True)
    assert forced["status"] == "succeeded", forced
    assert not group_exists(old.worker.pid)
    fixture_source(tmp_path, "alpha", version="repaired")
    # Enable restores the installed snapshot; explicitly stage the repaired code.
    assert (await operate(host, "update", id="alpha"))["status"] == "succeeded"
    assert (await operate(host, "enable", id="alpha"))["status"] == "succeeded"
    assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
        "version": "repaired"
    }


async def test_slow_activation_refreshes_dependency_before_first_service_call(
    host, tmp_path, monkeypatch
):
    import time

    for name, dependency in (("alpha", None), ("beta", "alpha")):
        source = fixture_source(tmp_path, name, dependency=dependency)
        result = await operate(host, "add", source=str(source), enable=True)
        assert result["status"] == "succeeded", result

    # Stand in for the tail of a slow activation. The dependency's original
    # observation is still valid, but will expire before the next health cycle.
    host.composition.runtime.health_interval = 10
    host.composition.runtime.health_ttl = 30
    members = ["alpha", "beta"]
    host.gated.update(members)
    for runtime in host.runtimes.values():
        runtime.admitted = False
    host.runtimes["alpha"].observed = time.time() - 26
    original_probe = host.probe
    probes = []

    async def probe(runtime):
        if runtime.name in host.gated:
            assert all(not host.runtimes[name].admitted for name in members)
            probes.append(runtime.name)
        return await original_probe(runtime)

    monkeypatch.setattr(host, "probe", probe)
    await host._resume(members)
    # Account for the time spent checking the installed environment after
    # readiness, without waiting for a timer or issuing a second service call.
    host.runtimes["alpha"].observed -= 5
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(create_app(host, manage_lifespan=False)),
        base_url="http://127.0.0.1:9876",
        headers={"Authorization": f"Bearer {host.token}"},
    ) as client:
        response = await client.post(
            "/_toolframe/v1/services/beta/beta.service/echo", json={}
        )
    assert response.status_code == 200, response.json()
    assert response.json() == {"version": "old"}
    assert probes == ["alpha"]


@pytest.mark.parametrize("ready", [True, False])
async def test_activation_health_can_come_due_while_writing_state(
    host, tmp_path, monkeypatch, ready
):
    import time

    source = fixture_source(tmp_path, "alpha")
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "succeeded", result
    host.composition.runtime.health_interval = 10
    host.composition.runtime.health_ttl = 30
    runtime = host.runtimes["alpha"]
    runtime.admitted = False
    host.gated.add("alpha")
    runtime.observed = time.time() - 18
    record, probe = host.record, host.probe
    writes, probes = [], []

    async def write(member, state, **kwargs):
        if member is runtime and state == "active" and "alpha" in host.gated:
            assert not member.admitted
            writes.append(member.observed)
            if len(writes) == 1:
                # Model time spent persisting the group before service admission.
                member.observed -= 3
        await record(member, state, **kwargs)

    async def check(member):
        if member is runtime and "alpha" in host.gated:
            assert not member.admitted
            probes.append(member.name)
            if not ready:
                return {"runtime": "ready", "business": "not_ready"}
        return await probe(member)

    with monkeypatch.context() as patch:
        patch.setattr(host, "record", write)
        patch.setattr(host, "probe", check)
        if ready:
            await host._resume(["alpha"])
            assert host.healthy_runtime("alpha")
            assert writes[-1] > writes[0]
            assert await host.call_service("alpha", "alpha.service", "echo", {}) == {
                "version": "old"
            }
        else:
            with pytest.raises(PluginError) as failed:
                await host._resume(["alpha"])
            assert failed.value.code == "health_failed"
            assert not runtime.admitted and "alpha" in host.gated
    assert probes == ["alpha"]


@pytest.mark.parametrize("failure", ["runtime", "business", "expired", "expires_soon"])
async def test_failed_admission_probe_keeps_entire_cohort_closed(
    host, monkeypatch, failure
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from toolframe_core.host import Runtime

    host.composition.runtime.health_interval = 1
    host.composition.runtime.health_ttl = 3
    members = ["first", "second"]
    host.runtimes = {
        name: Runtime(
            name,
            "generation",
            {"id": name},
            worker=SimpleNamespace(pid=42, request=AsyncMock()),
        )
        for name in members
    }
    host.gated.update(members)

    async def probe(runtime):
        if runtime.name == "second":
            if failure == "runtime":
                return {"runtime": "failed"}
            if failure == "business":
                return {"runtime": "ready", "business": "not_ready"}
            # The first result may still be fresh but expire before the next cycle.
            host.runtimes["first"].observed -= 4 if failure == "expired" else 2.65
        return {"runtime": "ready"}

    observed = AsyncMock(side_effect=probe)
    monkeypatch.setattr(host, "probe", observed)
    try:
        with pytest.raises(PluginError) as caught:
            await host._resume(members)
        assert caught.value.code == "health_failed"
        assert observed.await_count == 2
        assert host.gated == set(members)
        assert all(not runtime.admitted for runtime in host.runtimes.values())
    finally:
        host.runtimes.clear()
        host.gated.clear()


@pytest.mark.parametrize("interval", [30, 60])
async def test_long_health_interval_still_admits_fresh_workers(
    host, tmp_path, interval
):
    host.composition.runtime.health_interval = interval
    host.composition.runtime.health_ttl = 30
    source = fixture_source(tmp_path, "alpha")
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "succeeded", result
    assert host.healthy_runtime("alpha")


async def test_health_refresh_does_not_clear_a_cleanup_gate(host, tmp_path):
    source = fixture_source(tmp_path, "alpha")
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "succeeded", result
    runtime = host.runtimes["alpha"]
    async with host.mutation:
        # Hold a real root pending cleanup while the admission probe runs.
        root = host.begin_root("alpha")
        host.failed_roots.add(root.id)
        host.gated.add("alpha")
        host.cleanup_blocked.add("alpha")
        runtime.admitted = False
        runtime.observed = 0
        try:
            await host._resume(["alpha"])
            assert runtime.observed > 0 and runtime.health["runtime"] == "ready"
            assert "alpha" in host.gated
            with pytest.raises(PluginError) as caught:
                host.begin_root("alpha")
            assert caught.value.code == "plugin_reloading"
        finally:
            await host.end_root(root)
            host.gated.discard("alpha")


async def test_finished_call_cannot_reuse_its_path_inside_an_admitted_root(
    host, tmp_path
):
    source = fixture_source(tmp_path, "alpha")
    result = await operate(host, "add", source=str(source), enable=True)
    assert result["status"] == "succeeded", result
    root = host.begin_root("alpha")
    worker = host.runtimes["alpha"]
    late_call = {"root_id": root.id, "chain": ["alpha"], "alias": "late"}
    try:
        await host.invoke(root, "alpha", "alpha.service", "echo", {})
        # The worker and root are still live, but this invocation has returned.
        with pytest.raises(PluginError) as caught:
            await host.worker_call(worker, "service.call", late_call)
        assert caught.value.code == "stale_generation"
    finally:
        await host.end_root(root)

    # Once cleanup removes the root, even the original worker has no authority.
    with pytest.raises(PluginError) as caught:
        await host.worker_call(worker, "service.call", late_call)
    assert caught.value.code == "root_required"


async def test_resume_barrier_never_admits_a_partial_cohort(host):
    from types import SimpleNamespace

    from toolframe_core.host import Runtime

    observations = []

    async def first(method):
        observations.append(
            (host.runtimes["first"].admitted, host.runtimes["second"].admitted)
        )

    async def second(method):
        assert not host.runtimes["first"].admitted
        raise PluginError("resume_failed", "second cannot resume")

    host.runtimes = {
        "first": Runtime("first", "a", {}, worker=SimpleNamespace(request=first)),
        "second": Runtime("second", "b", {}, worker=SimpleNamespace(request=second)),
    }
    host.gated.update(host.runtimes)
    try:
        with pytest.raises(PluginError):
            await host._resume(["first", "second"])
        assert observations == [(False, False)]
        assert all(not r.admitted for r in host.runtimes.values())
        assert host.gated == {"first", "second"}
    finally:
        host.runtimes.clear()
        host.gated.clear()


async def test_cancel_during_drain_retains_generation_and_does_not_cancel_admitted_call(
    host, tmp_path
):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    old = host.runtimes["alpha"].generation
    call = asyncio.create_task(
        host.call_service("alpha", "alpha.service", "echo", {"delay": 2})
    )
    await until(lambda: bool(host.roots))
    operation = await host.submit("reload", {"id": "alpha"})

    async def is_draining():
        return (await host.state.operation(operation["id"]))["phase"] == "draining"

    await until(is_draining)
    host.cancellations.add(operation["id"])
    host.changed.set()
    result = await host.wait_operation(operation["id"])
    assert result["status"] == "cancelled", result
    assert host.runtimes["alpha"].generation == old and host.runtimes["alpha"].admitted
    assert await call == {"version": "old"}


async def test_manual_toml_edit_during_preparation_preserves_old_generation(
    host, tmp_path, monkeypatch
):
    source = fixture_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    old = host.runtimes["alpha"].generation
    prepare = host.packages.prepare

    async def edit_while_preparing(*args, **kwargs):
        candidate = await prepare(*args, **kwargs)
        host.config.path.write_text(
            host.config.path.read_text() + "\n# operator edit\n"
        )
        return candidate

    monkeypatch.setattr(host.packages, "prepare", edit_while_preparing)
    result = await operate(host, "reload", id="alpha")
    assert result["error"]["code"] == "stale_plan", result
    assert host.runtimes["alpha"].generation == old
    assert host.config.path.read_text().endswith("# operator edit\n")


async def test_cancelled_transaction_rolls_back_before_root_lease_is_released(
    host, tmp_path
):
    await install_storage(host)
    source = store_source(tmp_path, "alpha")
    assert (await operate(host, "add", source=str(source), enable=True))[
        "status"
    ] == "succeeded"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            host.call_service(
                "alpha", "alpha.service", "write", {"label": "never", "delay": 5}
            ),
            0.2,
        )
    # Periodic health probes can own read-only roots concurrently. The cancelled
    # transaction's write lease must be gone before the empty-store read below.
    assert all(root.read_only for root in host.roots.values())
    assert await host.call_service("alpha", "alpha.service", "read", {}) == []


async def test_invalid_composition_keeps_core_management_available(tmp_path):
    from toolframe_core.config import ConfigFile
    from toolframe_core.host import Host

    home = tmp_path / "broken-app"
    ConfigFile(home).initialize(port=12345)
    first = await Host.create(home)
    await first.start()
    await first.close()
    (home / "toolframe.toml").write_text("broken = [")
    second = await Host.create(home)
    try:
        await second.start()
        assert second.composition.application.port == 12345
        assert (await second.status())["core"] == "ready"
        assert (await second.status())["application"] == "not_ready"
        assert (await second.status())["configuration_error"][
            "code"
        ] == "configuration_invalid"
        assert (home / ".toolframe/endpoint.json").is_file()
    finally:
        await second.close()


async def test_core_crash_reconciles_surviving_worker_before_reactivation(tmp_path):
    import socket
    import sys

    from toolframe_core.config import ConfigFile, PluginRequest
    from toolframe_core.host import Host

    source = fixture_source(tmp_path, "survivor")
    implementation = source / "fixture/__init__.py"
    implementation.write_text(
        implementation.read_text()
        + """\n    async def dispose(self):
        import time
        await asyncio.to_thread(time.sleep, 30)
"""
    )
    home = tmp_path / "crash-app"
    config = ConfigFile(home)
    composition = config.initialize()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        composition.application.port = reservation.getsockname()[1]
    composition.runtime.disposal_timeout = 0.1
    composition.plugins["survivor"] = PluginRequest(source=str(source), enabled=True)
    composition.packages.find_links = [str(wheelhouse())]
    atomic_write(config.path, tomlkit.dumps(composition.model_dump()))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "toolframe_core.cli",
        "--home",
        str(home),
        "serve",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    second = None
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{composition.application.port}", trust_env=False
        ) as client:
            async with asyncio.timeout(15):
                while True:
                    try:
                        token = (
                            (home / ".toolframe/management.token").read_text().strip()
                        )
                        status = (
                            await client.get(
                                "/_toolframe/v1/status",
                                headers={"Authorization": "Bearer " + token},
                            )
                        ).json()
                        if status["application"] == "ready":
                            break
                    except httpx.HTTPError, FileNotFoundError:
                        pass
                    await asyncio.sleep(0.05)
        assert status["plugins"][0]["active"]
        worker_pid = status["plugins"][0]["runtime"]["pid"]
        process.kill()
        await process.wait()
        second = await Host.create(home)
        await second.start(apply=False)
        assert second.orphans["survivor"]["pid"] == worker_pid
        result = await operate(second, "enable", id="survivor")
        assert result["error"]["code"] == "cleanup_failed"
        assert not second.runtimes
        result = await operate(second, "stop", id="survivor", force=True)
        assert result["status"] == "succeeded", result
        assert not second.orphans
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if second:
            if "survivor" in second.orphans:
                await second.stop_orphan("survivor")
            await second.close()

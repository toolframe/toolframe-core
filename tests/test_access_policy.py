"""Saved access policy, startup overrides and authentication failure defaults."""

import pytest
import tomlkit
from toolframe_sdk import PluginError

from toolframe_core import cli
from toolframe_core.access import Identity
from toolframe_core.config import ConfigFile, atomic_write
from toolframe_core.host import Host
from toolframe_core.process import child_environment
from toolframe_core.templates import initialize_template


def test_new_and_legacy_configuration_have_distinct_defaults(tmp_path):
    config = ConfigFile(tmp_path)
    assert config.initialize().access.failure_mode == "closed"
    assert config.read()[0].access.failure_mode == "closed"
    document = tomlkit.parse(config.path.read_text())
    del document["access"]["failure_mode"]
    atomic_write(config.path, tomlkit.dumps(document))
    before = config.path.read_bytes()
    assert config.read()[0].access.failure_mode == "public"
    assert config.path.read_bytes() == before


@pytest.mark.parametrize("value", ["", "PUBLIC", "protected ", "off"])
def test_invalid_environment_mode_stops_serve(tmp_path, monkeypatch, capsys, value):
    async def unexpected_start(server):
        pytest.fail("An invalid access mode must stop startup before serving")

    monkeypatch.setattr(cli.uvicorn.Server, "main_loop", unexpected_start)
    config = ConfigFile(tmp_path)
    config.initialize(port=0)
    before = config.path.read_bytes()
    monkeypatch.setenv("TOOLFRAME_ACCESS_MODE", value)
    assert cli.main(["--home", str(tmp_path), "serve"]) != 0
    assert (
        "TOOLFRAME_ACCESS_MODE must be public or protected" in capsys.readouterr().err
    )
    assert not (tmp_path / ".toolframe/endpoint.json").exists()
    assert config.path.read_bytes() == before


async def test_environment_mode_is_host_scoped_and_never_saved(tmp_path, monkeypatch):
    config = ConfigFile(tmp_path)
    composition = config.initialize()
    composition.access.mode = "protected"
    composition.access.local_control = False
    composition.mcp_access.mode = "protected"
    atomic_write(config.path, tomlkit.dumps(composition.model_dump()))
    before = config.path.read_bytes()
    monkeypatch.setenv("TOOLFRAME_ACCESS_MODE", "public")
    assert "TOOLFRAME_ACCESS_MODE" not in child_environment()
    host = await Host.create(tmp_path)
    try:
        await host.start()
        monkeypatch.delenv("TOOLFRAME_ACCESS_MODE")
        await host.refresh()
        expected = {
            "mode": "public",
            "configured": "protected",
            "environment_mode": "public",
            "reason": "environment_override",
        }
        assert (await host.status())["access"] == expected
        catalog = await host.access.manage(Identity(operator=True), "catalog", {})
        assert catalog["entrances"]["dashboard"] == expected
        assert catalog["policy"]["mode"] == "protected"
        assert catalog["entrances"]["mcp"]["configured"] == "protected"
        assert catalog["entrances"]["mcp"]["mode"] == "unavailable"
        assert (await host.access.admit(Identity())).all_business
        with pytest.raises(PluginError) as error:
            await host.access.admit(Identity(local=True), ["system.plugins.manage"])
        assert error.value.code == "authentication_required"
        saved = await host.state.meta("last_valid_composition")
        assert saved["access"]["mode"] == "protected"
    finally:
        await host.close()
    assert config.path.read_bytes() == before
    restarted = await Host.create(tmp_path)
    try:
        await restarted.start()
        status = await restarted.access.mode()
        assert "environment_mode" not in status
        assert status["configured"] == "protected" and status["mode"] == "waiting"
    finally:
        await restarted.close()


@pytest.mark.parametrize("failure,mode", [("closed", "waiting"), ("public", "public")])
async def test_protected_override_respects_auth_failure_policy(
    tmp_path, monkeypatch, failure, mode
):
    config = ConfigFile(tmp_path)
    config.initialize()
    monkeypatch.setenv("TOOLFRAME_ACCESS_MODE", "protected")
    host = await Host.create(tmp_path)
    try:
        await host.start()
        status = await host.access.manage(
            Identity(local=True),
            "policy",
            {
                "mode": "public",
                "failure_mode": failure,
                "expected_revision": config.revision,
            },
        )
        assert status["configured"] == "public"
        assert status["environment_mode"] == "protected"
        assert status["mode"] == mode and status["reason"] == "auth_unavailable"
        assert config.read()[0].access.mode == "public"
    finally:
        await host.close()


@pytest.mark.parametrize(
    "explicit,expected", [(None, "closed"), ("public", "public"), ("closed", "closed")]
)
async def test_new_template_preserves_explicit_failure_policy(
    tmp_path, explicit, expected
):
    template = tmp_path / "template.toml"
    source = '[application]\nid="template"\n[access]\nmode="protected"\n'
    if explicit:
        source += f'failure_mode="{explicit}"\n'
    template.write_text(source)
    config = ConfigFile(tmp_path / "app")
    await initialize_template(config, str(template))
    assert config.read()[0].access.failure_mode == expected


@pytest.mark.parametrize(
    "previous,explicit,expected",
    [
        ("public", None, "closed"),
        ("protected", None, "public"),
        ("public", "public", "public"),
        ("public", "closed", "closed"),
    ],
)
async def test_selecting_protected_preserves_prior_policy(
    tmp_path, previous, explicit, expected
):
    config = ConfigFile(tmp_path)
    config.initialize()
    document = tomlkit.parse(config.path.read_text())
    document["access"]["mode"] = previous
    del document["access"]["failure_mode"]
    if explicit:
        document["access"]["failure_mode"] = explicit
    atomic_write(config.path, tomlkit.dumps(document))
    host = await Host.create(tmp_path)
    await host.start()
    try:
        await host.access.manage(
            Identity(local=True),
            "policy",
            {
                "mode": "protected",
                "expected_revision": config.revision,
            },
        )
        assert config.read()[0].access.failure_mode == expected
        assert host.composition.access.failure_mode == expected
    finally:
        await host.close()


async def test_failure_policy_validation_authority_and_revision(tmp_path):
    config = ConfigFile(tmp_path)
    config.initialize()
    host = await Host.create(tmp_path)
    await host.start()
    try:
        before = config.path.read_bytes()
        for value in (None, [], True, "open"):
            with pytest.raises(PluginError) as error:
                await host.access.manage(
                    Identity(local=True),
                    "policy",
                    {
                        "mode": "protected",
                        "failure_mode": value,
                        "expected_revision": config.revision,
                    },
                )
            assert error.value.code == "invalid_request"
        for identity, revision in (
            (Identity(), config.revision),
            (Identity(local=True), "stale"),
        ):
            with pytest.raises(PluginError):
                await host.access.manage(
                    identity,
                    "policy",
                    {
                        "mode": "protected",
                        "failure_mode": "public",
                        "expected_revision": revision,
                    },
                )
        assert config.path.read_bytes() == before
    finally:
        await host.close()

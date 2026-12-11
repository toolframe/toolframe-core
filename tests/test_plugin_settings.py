"""Plugin-scoped public settings are typed and belong to a reviewed candidate."""

import json
import shutil

import pytest
from test_host import fixture_source, host, operate  # noqa: F401
from toolframe_sdk import PluginError

from toolframe_core.host import Host
from toolframe_core.plugin_settings import effective_config


@pytest.mark.parametrize(
    ("kind", "raw", "expected"),
    [
        ("string", "", ""),
        ("string", " true ", " true "),
        ("boolean", "false", False),
        ("integer", "-3", -3),
        ("number", "2.5e1", 25.0),
        ("array", '["a,b","c"]', ["a,b", "c"]),
        ("array", "[]", []),
    ],
)
def test_declared_field_uses_exact_registered_name(kind, raw, expected):
    schema = {
        "properties": {
            "a_field": {"type": kind, "x-toolframe-env": True},
            "local_only": True,
        }
    }
    if kind == "array":
        schema["properties"]["a_field"]["items"] = {"type": "string"}
    env = {
        "TOOLFRAME_PLUGIN__FOO__BAR___A_FIELD": raw,
        "TOOLFRAME_PLUGIN__FOO__A_FIELD": "unrelated",
        "TOOLFRAME_PLUGIN__FOO__BAR___LOCAL_ONLY": "unmarked",
        "TOOLFRAME_PLUGIN__FOO__BAR___AWS_ACCESS_KEY_ID": "private",
    }
    configured = {"local_only": "from TOML"}
    value = effective_config("foo--bar-", schema, configured, env)
    assert value == {"a_field": expected, "local_only": "from TOML"}
    assert type(value["a_field"]) is type(expected)
    assert configured == {"local_only": "from TOML"}
    assert effective_config("foo--bar-", schema, {}, {}) == {}


@pytest.mark.parametrize(
    ("spec", "raw"),
    [
        ({"type": "integer"}, "1.0"),
        ({"type": "integer"}, "true"),
        ({"type": "integer"}, "01"),
        ({"type": "integer", "minimum": 1}, "0"),
        ({"type": "number"}, "NaN"),
        ({"type": "number"}, "1e999"),
        ({"type": "boolean"}, "TRUE"),
        ({"type": "boolean"}, "1"),
        ({"type": "string", "minLength": 1}, ""),
        ({"type": "array", "items": {"type": "string"}}, "a,b"),
        ({"type": "array", "items": {"type": "string"}}, '[1,"two"]'),
        ({"type": "array", "items": {"type": "string", "maxLength": 2}}, '["long"]'),
    ],
)
def test_invalid_explicit_value_fails_with_source_and_field(spec, raw):
    name = "TOOLFRAME_PLUGIN__TEST__VALUE"
    schema = {"properties": {"value": {**spec, "x-toolframe-env": True}}}
    with pytest.raises(PluginError) as error:
        effective_config("test", schema, {"value": 1}, {name: raw})
    assert error.value.code == "config_invalid"
    assert error.value.details["source"] == name
    assert error.value.details["path"][0] == "value"
    assert error.value.details["plugin_id"] == "test"


@pytest.mark.parametrize(
    ("field", "spec"),
    [
        ("with-hyphen", {"type": "string"}),
        ("two__parts", {"type": "string"}),
        ("credentials", {"type": "object"}),
        ("policy", {"type": "array", "items": {"type": "object"}}),
        ("private", {"type": "string", "writeOnly": True}),
        ("private", {"type": "string", "x-secret": True}),
        ("private", {"type": "string", "format": "password"}),
        ("aws_profile", {"type": "string"}),
        ("aws_access_key_id", {"type": "string"}),
        ("aws_secret_access_key", {"type": "string"}),
        ("aws_session_token", {"type": "string"}),
    ],
)
def test_invalid_opt_in_fails_even_without_an_override(field, spec):
    schema = {"properties": {field: {**spec, "x-toolframe-env": True}}}
    with pytest.raises(PluginError, match="x-toolframe-env"):
        effective_config("test", schema, {}, {})


def test_unresolved_schema_reference_reports_a_safe_preflight_error():
    schema = {"properties": {"opaque": {"$ref": "#/$defs/missing"}}}
    with pytest.raises(PluginError) as error:
        effective_config("test", schema, {"opaque": "private-input"}, {})
    assert error.value.code == "config_invalid"
    assert "private-input" not in json.dumps(error.value.as_dict())


async def test_plan_refresh_and_retained_restart_use_effective_config(
    host,  # noqa: F811 -- imported pytest fixture
    tmp_path,
    monkeypatch,
):
    source = fixture_source(tmp_path, "configured")
    module = source / "fixture/__init__.py"
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 1, "x-toolframe-env": True},
            "scopes": {
                "type": "array",
                "items": {"type": "string"},
                "x-toolframe-env": True,
            },
        },
        "required": ["count"],
    }
    module.write_text(
        module.read_text()
        .replace("id='configured',", f"id='configured', config_schema={schema!r},")
        .replace("return {'version': 'old'}", "return self.context.config")
    )
    count = "TOOLFRAME_PLUGIN__CONFIGURED__COUNT"
    scopes = "TOOLFRAME_PLUGIN__CONFIGURED__SCOPES"
    monkeypatch.setenv(count, "8")
    monkeypatch.setenv(scopes, '["first","second"]')
    toml = {"count": 16, "scopes": ["original"]}
    added = await operate(host, "add", source=str(source), config=toml)
    assert added["status"] == "succeeded", added
    reviewed = (await operate(host, "plan", action="enable", id="configured"))["result"]
    assert reviewed["target_candidate"] == added["result"]["candidate"]
    monkeypatch.setenv(count, "9")
    stale = await operate(host, "enable", id="configured", plan_id=reviewed["plan_id"])
    assert stale["error"]["code"] == "stale_plan"
    assert not host.config.read()[0].plugins["configured"].enabled
    monkeypatch.setenv(count, "8")
    assert (
        await operate(host, "enable", id="configured", plan_id=reviewed["plan_id"])
    )["status"] == "succeeded"
    assert await host.call_service("configured", "configured.service", "echo", {}) == {
        "count": 8,
        "scopes": ["first", "second"],
    }
    original = host.config.path.read_bytes()
    monkeypatch.setenv(count, "invalid-example-value")
    bad = await operate(host, "plan", action="apply")
    assert bad["error"]["code"] == "config_invalid"
    assert count in bad["error"]["message"]
    assert "invalid-example-value" not in json.dumps(bad)
    assert host.runtimes["configured"].candidate["id"] == reviewed["target_candidate"]
    monkeypatch.setenv(count, "3")
    plan = (await operate(host, "plan", action="apply"))["result"]
    candidate = plan["candidates"]["configured"]
    assert candidate != reviewed["target_candidate"]
    monkeypatch.delenv(scopes)
    assert (await operate(host, "apply", plan_id=plan["plan_id"]))["error"][
        "code"
    ] == "stale_plan"
    monkeypatch.setenv(scopes, '["first","second"]')
    assert (await operate(host, "apply", plan_id=plan["plan_id"]))[
        "status"
    ] == "succeeded"
    assert host.runtimes["configured"].candidate["id"] == candidate
    assert host.runtimes["configured"].candidate["config"]["count"] == 3
    await host.close()
    shutil.rmtree(source)
    monkeypatch.delenv(count)
    monkeypatch.delenv(scopes)
    restarted = await Host.create(host.home)
    try:
        await restarted.start()
        runtime = restarted.runtimes["configured"]
        assert runtime.candidate["id"] != candidate
        assert (
            await restarted.call_service("configured", "configured.service", "echo", {})
            == toml
        )
        assert restarted.config.path.read_bytes() == original
        assert restarted.config.read()[0].plugins["configured"].config == toml
    finally:
        await restarted.close()

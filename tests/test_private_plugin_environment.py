"""Exercise the scoped environment at real build, worker and journal boundaries."""

# ruff: noqa: F811 -- shared pytest fixture imported from test_host.
import json
import sys

import httpx
import pytest
from test_host import fixture_source, host, operate  # noqa: F401
from toolframe_sdk import PluginError
from toolframe_sdk.plugin_env import PRIVATE_AWS_KEYS, environment_name

from toolframe_core.api import create_app
from toolframe_core.host import Host
from toolframe_core.packages import command
from toolframe_core.plugin_settings import effective_config


async def test_build_and_metadata_exclude_scoped_settings_and_workers_receive_only_their_private_keys(
    host,
    tmp_path,
    monkeypatch,
):
    private = {}
    for name in ("foo", "foo--bar"):
        values = {
            environment_name(name, key): f"private-{name}-{key}"
            for key in PRIVATE_AWS_KEYS
        }
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        private[name] = values
    monkeypatch.setenv("TOOLFRAME_PLUGIN__FOO__REGION", "west")
    monkeypatch.setenv("TOOLFRAME_PLUGIN__FOO__UNKNOWN", "ignored")
    monkeypatch.setenv("TOOLFRAME_S3_BUCKET", "retired-name")
    monkeypatch.setenv("FIXTURE_LIVE_HOME", str(host.home))
    keys = await command(
        sys.executable,
        "-c",
        "import json, os; print(json.dumps([k for k in os.environ if k.startswith('TOOLFRAME_PLUGIN__')]))",
    )
    assert json.loads(keys) == []

    for name, values in private.items():
        source = fixture_source(tmp_path, name)
        module = source / "fixture/__init__.py"
        module.write_text(
            "import os, sys\n"
            "scoped = sorted(k for k in os.environ if k.startswith('TOOLFRAME_PLUGIN__'))\n"
            "if scoped and ('--host-token' not in sys.argv or os.getcwd() != os.environ['FIXTURE_LIVE_HOME']):\n"
            "    raise RuntimeError('Scoped environment reached a preflight worker')\n"
            + module.read_text().replace(
                "return {'version': 'old'}",
                "if params.get('fail'):\n"
                "            private = os.environ[scoped[0]]\n"
                "            print('Worker output ' + private, file=sys.stderr, flush=True)\n"
                "            raise RuntimeError('Worker error ' + private)\n"
                "        return {'keys': scoped, 'legacy': 'TOOLFRAME_S3_BUCKET' in os.environ, 'config': self.context.config}",
            )
        )
        added = await operate(host, "add", source=str(source), enable=True)
        assert added["status"] == "succeeded", added
        report = await host.call_service(name, name + ".service", "echo", {})
        assert report == {"keys": sorted(values), "legacy": True, "config": {}}
        with pytest.raises(PluginError) as failure:
            await host.call_service(name, name + ".service", "echo", {"fail": True})
        assert "[REDACTED]" in failure.value.message
        assert any("[REDACTED]" in line for line in host.runtimes[name].worker.logs)

    first_id = host.runtimes["foo"].candidate["id"]
    validated = await operate(host, "validate", id="foo", runtime=True)
    assert validated["status"] == "succeeded", validated
    monkeypatch.setenv(
        environment_name("foo", "AWS_PROFILE"), "rotated-private-profile"
    )
    assert (await operate(host, "reload", id="foo"))["status"] == "succeeded"
    assert host.runtimes["foo"].candidate["id"] == first_id
    assert "rotated-private-profile" in host.runtimes["foo"].worker.private_values
    output = json.dumps(await host.status()) + json.dumps(await host.state.operations())
    await host.close()
    files = [
        host.config.path,
        host.home / "toolframe.lock",
        host.home / "data/core.sqlite",
    ]
    for value in [
        "rotated-private-profile",
        *(v for values in private.values() for v in values.values()),
    ]:
        assert value not in output
        assert all(value.encode() not in path.read_bytes() for path in files)


@pytest.mark.parametrize(
    "key",
    [
        "AWS_PROFILE",
        "aws_access_key_id",
        "aws_secret_access_key",
        "AWS_SESSION_TOKEN",
        "TOOLFRAME_PLUGIN__FOO__AWS_ACCESS_KEY_ID",
    ],
)
async def test_reserved_config_is_rejected_before_any_managed_write(host, key):
    config = {key: "private-input-value"}
    before = await host.state.operations()
    original = host.config.path.read_bytes()
    with pytest.raises(PluginError) as submit:
        await host.submit("add", {"id": "foo", "source": "./foo", "config": config})
    with pytest.raises(PluginError):
        effective_config("foo", {"additionalProperties": True}, config, {})
    with pytest.raises(PluginError):
        host.config.edit(
            host.config.revision,
            lambda doc: doc["plugins"].update(
                {"foo": {"source": "./foo", "config": config}}
            ),
        )
    assert "private-input-value" not in json.dumps(submit.value.as_dict())
    assert host.config.path.read_bytes() == original
    assert await host.state.operations() == before
    # A hand-edited file also fails before refresh publishes desired state.
    with host.config.path.open("a") as stream:
        stream.write(
            f'\n[plugins.foo]\nsource="./foo"\n[plugins.foo.config]\n{key}="private-input-value"\n'
        )
    with pytest.raises(PluginError) as read:
        await host.refresh()
    assert "private-input-value" not in json.dumps(read.value.as_dict())
    assert host.composition.plugins.get("foo") is None
    assert "private-input-value" not in json.dumps(
        await host.state.meta("last_valid_composition")
    )
    exported = host.redact_composition({"plugins": {"foo": {"config": config}}})
    assert exported["plugins"]["foo"]["config"][key] == "[REDACTED]"


@pytest.mark.parametrize(
    "params",
    [
        {"AWS_PROFILE": "private-input-value"},
        {"config": [{"aws_access_key_id": "private-input-value"}]},
        {"config": {"nested": [{"aws_secret_access_key": "private-input-value"}]}},
        {
            "config": {
                "extra": {"TOOLFRAME_PLUGIN__FOO__AWS_PROFILE": "private-input-value"}
            }
        },
        {"extra": {"TOOLFRAME_PLUGIN__FOO__AWS_SESSION_TOKEN": "private-input-value"}},
    ],
)
async def test_misplaced_private_inputs_never_enter_operations(host, params):
    before = await host.state.operations()
    app = create_app(host, manage_lifespan=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://127.0.0.1:9876",
        headers={"Authorization": f"Bearer {host.token}"},
    ) as client:
        response = await client.post(
            "/_toolframe/v1/operations",
            json={"action": "add", "params": {"source": "./foo", **params}},
        )
    assert response.status_code == 422
    assert "private-input-value" not in response.text
    assert await host.state.operations() == before
    for path in (host.home / "data").glob("core.sqlite*"):
        assert b"private-input-value" not in path.read_bytes()


async def test_misplaced_private_toml_field_never_enters_diagnostics(host):
    with host.config.path.open("a") as stream:
        stream.write(
            '\n[plugins.foo]\nsource="./foo"\naws_secret_access_key="private-input-value"\n'
        )
    with pytest.raises(PluginError) as error:
        await host.refresh()
    assert "private-input-value" not in json.dumps(error.value.as_dict())


async def test_existing_composition_with_a_reserved_key_remains_repairable(host):
    previous = host.composition.model_dump()
    previous["access"]["mode"] = "protected"
    previous["plugins"]["foo"] = {
        "source": "./foo",
        "config": {
            "aws_profile": "ready",
            "rules": [
                {"limit": 3, "TOOLFRAME_PLUGIN__FOO__AWS_PROFILE": "legacy-private"}
            ],
        },
    }
    await host.state.set_meta("last_valid_composition", previous)
    await host.close()
    with host.config.path.open("a") as stream:
        stream.write(
            '\n[plugins.foo]\nsource="./foo"\n[[plugins.foo.config.rules]]\n'
            'aws_secret_access_key="private-input-value"\n'
        )
    original = host.config.path.read_bytes()
    restarted = await Host.create(host.home)
    try:
        assert restarted.configuration_error["code"] == "config_invalid"
        assert restarted.composition.access.mode == "protected"
        assert restarted.composition.plugins["foo"].config == {"rules": [{"limit": 3}]}
        snapshot = await restarted.state.meta("last_valid_composition")
        assert snapshot["plugins"]["foo"]["config"] == {"rules": [{"limit": 3}]}
        assert restarted.redact("ready") == "ready"
        assert "private-input-value" not in json.dumps(restarted.configuration_error)
        assert "private-input-value" not in json.dumps(await restarted.status())
        assert host.config.path.read_bytes() == original
    finally:
        await restarted.close()


async def test_public_structured_settings_round_trip_to_the_worker(host, tmp_path):
    source = fixture_source(tmp_path, "rules")
    module = source / "fixture/__init__.py"
    schema = {
        "type": "object",
        "properties": {
            "policies": {"type": "array", "items": {"type": "object"}},
            "roles": {"type": "object"},
        },
        "additionalProperties": False,
    }
    module.write_text(
        module.read_text()
        .replace("id='rules',", f"id='rules', config_schema={schema!r},")
        .replace("return {'version': 'old'}", "return self.context.config")
    )
    settings = {
        "policies": [
            {"names": ["first", "second"], "nested": {"aws_profile_label": "public"}}
        ],
        "roles": {"enabled": True, "limits": [1, 3]},
    }
    result = await operate(
        host, "add", source=str(source), config=settings, enable=True
    )
    assert result["status"] == "succeeded", result
    assert host.config.read()[0].plugins["rules"].config == settings
    assert host.runtimes["rules"].candidate["config"] == settings
    assert await host.call_service("rules", "rules.service", "echo", {}) == settings


async def test_profile_names_preserve_control_status_and_plugin_identity(
    host, tmp_path, monkeypatch
):
    name = "object-store-s3"
    source = fixture_source(tmp_path, name)
    module = source / "fixture/__init__.py"
    profile_key = environment_name(name, "AWS_PROFILE")
    module.write_text(
        "import os\n"
        + module.read_text()
        + "\n    async def health(self):\n"
        + f"        return {{'runtime': 'ready', 'business': 'ready', 'message': 'Using ' + os.environ[{profile_key!r}]}}\n"
    )
    for profile in ("ready", name):
        monkeypatch.setenv(profile_key, profile)
        if profile == "ready":
            operation = await operate(host, "add", source=str(source), enable=True)
        else:
            operation = await operate(host, "reload", id=name)
        assert operation["status"] == "succeeded", operation
        status = await host.status()
        assert status["core"] == "ready"
        (row,) = status["plugins"]
        assert row["id"] == name
        assert row["runtime"]["health"] == {
            "runtime": "ready",
            "business": "ready",
            "message": "Using [REDACTED]",
        }

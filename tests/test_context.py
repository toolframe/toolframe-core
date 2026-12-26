import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from jsonschema import Draft202012Validator
from test_cli import initialized_home, install_client
from test_diagnostics import candidate
from toolframe_sdk import Principal, Requirement, Resource

from toolframe_core import cli, context
from toolframe_core.access import Access
from toolframe_core.api import create_app
from toolframe_core.config import ConfigFile
from toolframe_core.graph import Graph
from toolframe_core.host import Host


def test_context_schema_and_missing_token_are_offline_and_read_only(tmp_path, capsys):
    home = tmp_path / "absent"
    command = ["--home", str(home), "context", "--json"]
    assert cli.main([*command, "--schema"]) == 0
    schema = json.loads(capsys.readouterr().out)
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["schema_version"]["const"] == 1
    assert cli.main(command) == 4
    assert (
        json.loads(capsys.readouterr().err)["error"]["code"]
        == "authentication_required"
    )
    assert not home.exists()


async def test_context_requires_management_read_permission(tmp_path):
    ConfigFile(tmp_path).initialize()
    host = await Host.create(tmp_path)
    try:
        transport = httpx.ASGITransport(
            app=create_app(host, manage_lifespan=False), client=("192.0.2.1", 1234)
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            url = "/_toolframe/v1/context"
            assert (await client.get(url)).status_code == 401
            response = await client.get(
                url, headers={"Authorization": f"Bearer {host.token}"}
            )
            assert response.status_code == 200
            assert response.json()["principal"]["kind"] == "operator"
            assert host.token not in response.text
    finally:
        await host.close()


def test_context_passes_exact_filters(tmp_path, monkeypatch, capsys):
    home = initialized_home(tmp_path)
    token = home / ".toolframe/management.token"
    token.parent.mkdir()
    token.write_text("existing")

    def handler(request):
        assert request.method == "GET" and request.url.path == "/_toolframe/v1/context"
        assert request.headers["authorization"] == "Bearer existing"
        assert dict(request.url.params) == {"plugin": "app", "tool": "app__find"}
        return httpx.Response(200, json={"schema_version": 1})

    install_client(monkeypatch, handler)
    assert (
        cli.main(
            [
                "--home",
                str(home),
                "context",
                "--json",
                "--plugin",
                "app",
                "--tool",
                "app__find",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1}


@pytest.fixture
def context_host(tmp_path):
    service = candidate("db")
    definition = service["definition"]
    definition["authorization"]["scopes"] = {"db.read": {"title": "Read"}}
    definition["services"]["db.service"]["methods"]["read"].update(
        audience="business",
        required_scopes=["db.read"],
        input_schema={
            "type": "object",
            "properties": {
                "password": {"default": "hidden-value"},
                "pin": {"writeOnly": True, "examples": ["hidden-pin"]},
                "uri": {"default": "https://user:private@localhost/path"},
            },
        },
    )
    service.update(
        entrypoint="db:plugin",
        source={"kind": "local", "path": str(tmp_path / "plugins/db")},
    )
    app = candidate(
        "app",
        requires={"db": Requirement(service="db.service")},
        resources=(
            Resource(
                id="find",
                kind="mcp.tool",
                data={"service": "db.service", "method": "read"},
            ),
            Resource(
                id="local",
                kind="mcp.tool",
                data={"service": "app.service", "method": "read"},
            ),
        ),
    )
    app["definition"]["resources"][0]["required_scopes"] = ["app.use"]
    app["definition"]["authorization"]["scopes"] = {
        "app.use": {"title": "Search"},
        "app.preview": {"title": "Preview"},
    }
    app["definition"]["services"]["app.service"]["methods"]["read"].update(
        audience="business", required_scopes=["app.use"]
    )
    broken = candidate(
        "broken", requires={"missing": Requirement(service="no.service")}
    )
    graph = Graph(
        {
            "app": app,
            "db": service,
            "broken": broken,
            "mcp": candidate("mcp", provider="mcp"),
        },
        {},
    )
    newer = candidate("db", version="2.0.0")
    newer["source"] = {"kind": "local", "path": str(tmp_path.parent / "outside")}
    rows = [
        {"id": name, "last_candidate": "updated" if name == "db" else None}
        for name in [*graph.definitions, "disabled"]
    ]
    state = SimpleNamespace(
        plugins=AsyncMock(return_value=rows),
        candidate=AsyncMock(return_value=newer),
        secrets=set(),
        meta=AsyncMock(
            return_value={
                "epoch": "live",
                "resources": [
                    item.model_dump() for item in graph.resources({"app": "g"})
                ],
            }
        ),
    )
    host = SimpleNamespace(
        home=tmp_path,
        state=state,
        graph=graph,
        token="TEST_SECRET",
        composition=SimpleNamespace(
            plugins={
                n["id"]: SimpleNamespace(enabled=n["id"] != "disabled", config={})
                for n in rows
            }
        ),
        gated=set(),
        publication={"mcp": {"epoch": "live", "state": "available"}},
        epoch="live",
        runtimes={
            n: SimpleNamespace(admitted=True, generation="g", candidate=v)
            for n, v in graph.candidates.items()
            if n != "broken"
        },
    )
    host.access = Access(host)
    host.redact = lambda obj: Host.redact(host, obj)
    host.healthy_runtime = lambda n: n in host.runtimes
    return host


async def test_context_joins_selected_cross_plugin_contracts_without_loading_code(
    tmp_path, context_host
):
    host = context_host
    actor = Principal(
        kind="password",
        credential_id="hidden-credential",
        scopes=("system.plugins.read",),
    )
    result = await context.snapshot(host, actor)
    Draft202012Validator(context.Context.model_json_schema()).validate(result)
    encoded = json.dumps(result)
    for value in (
        "hidden-",
        "never-publish-this",
        "private@",
        str(tmp_path.parent),
        "hidden-credential",
    ):
        assert value not in encoded
    plugins = {p["id"]: p for p in result["plugins"]}
    assert plugins["db"]["active"]["entrypoint"] == "db:plugin"
    assert plugins["db"]["active"]["local_path"] == "plugins/db"
    assert plugins["db"]["candidate"]["local_path"] is None
    assert plugins["db"]["active"]["version"] == "1.0.0"
    assert plugins["db"]["candidate"]["version"] == "2.0.0"
    assert plugins["disabled"]["state"] == "disabled"
    assert plugins["broken"]["blocked_by"] == ["no.service"]
    assert all(not m["directly_callable"] for m in result["methods"])
    selected = await context.snapshot(
        host, Principal(kind="operator"), tool="app__find"
    )
    assert [p["id"] for p in selected["plugins"]] == ["app", "db"]
    assert len(selected["methods"]) == 1 and selected["methods"][0]["directly_callable"]
    (tool,) = selected["tools"]
    assert tool["target_owner"] == "db" and tool["published"]
    assert tool["required_scopes"] == ["app.use", "db.read"]
    assert not (await context.snapshot(host, actor, plugin="db"))["tools"]
    host.epoch = "pending"
    assert not (await context.snapshot(host, actor))["tools"][0]["published"]
    assert not (await context.snapshot(host, actor, tool="unknown"))["plugins"]


@pytest.mark.parametrize(
    ("effective", "expected"),
    [
        (
            ("db.read", "app.use", "app.preview", "db.read"),
            ["app.preview", "app.use", "db.read"],
        ),
        ((), []),
    ],
    ids=["paired-ui", "explicitly-empty"],
)
async def test_context_uses_effective_tool_scopes_without_changing_method_scopes(
    context_host, effective, expected
):
    context_host.graph.mcp_scopes = {
        "app/mcp.tool/find": effective,
        "app/mcp.tool/local": ("app.use",),
    }
    result = await context.snapshot(context_host, Principal(kind="operator"))
    tools = {t["name"]: t for t in result["tools"]}
    assert tools["app__find"]["required_scopes"] == expected
    assert tools["app__find"]["published"]
    assert tools["app__local"]["required_scopes"] == ["app.use"]
    methods = {m["service"]: m for m in result["methods"]}
    assert methods["db.service"]["required_scopes"] == ["db.read"]
    assert methods["app.service"]["required_scopes"] == ["app.use"]

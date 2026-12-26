"""Exercise the CLI against the gateway, with a separately packaged test tool."""

# ruff: noqa: F811 -- shared Host fixture
import asyncio
import json
import os
import sys
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from dependencies import source as dependency_source
from mcp import types
from test_host import fixture_source, host, operate  # noqa: F401
from toolframe_sdk import PluginError
from toolframe_sdk.http import HttpServer

from toolframe_core import cli, mcp_cli
from toolframe_core.access import Identity
from toolframe_core.api import create_app
from toolframe_core.process import child_environment


@pytest.mark.parametrize(
    "body", ["[]", "null", "{", "{} {}", '{"n":NaN}', '{"n":1e999}']
)
def test_stdin_requires_one_finite_object(tmp_path, monkeypatch, capsys, body):
    monkeypatch.setattr(sys, "stdin", StringIO(body))
    command = [
        "mcp",
        "call",
        "demo__echo",
        "--home",
        str(tmp_path),
        "--stdin",
        "--json",
    ]
    assert cli.main(command) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_input"
    assert not any(tmp_path.iterdir())


def test_mcp_key_stays_out_of_argv_processes_and_diagnostics(
    tmp_path, monkeypatch, capsys
):
    key = "tf_mcp_" + "q" * 43
    monkeypatch.setenv("TOOLFRAME_MCP_KEY", key)
    assert "TOOLFRAME_MCP_KEY" not in child_environment()
    with pytest.raises(SystemExit):
        cli.main(["mcp", "list", "--key", key])
    assert key not in capsys.readouterr().err
    monkeypatch.setenv("TOOLFRAME_MCP_KEY", "not-an-mcp-key")
    assert cli.main(["--home", str(tmp_path), "--json", "mcp", "list"]) == 4
    failure = capsys.readouterr()
    assert "not-an-mcp-key" not in failure.out + failure.err
    assert json.loads(failure.out)["error"]["code"] == "mcp_authentication"
    assert not any(tmp_path.iterdir())


def test_component_metadata_and_echoed_secrets_are_private():
    secret = "tf_mcp_" + "x" * 43
    payload = {
        "count": 3,
        "password": "private-password",
        "echo": secret,
        secret: secret,
    }
    result = types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload))],
        structuredContent=payload,
        _meta={"hidden": "component-only"},
    )
    safe = mcp_cli._result(result, {secret})
    assert safe["structuredContent"]["count"] == 3
    assert "count" in safe["content"][0]["text"]
    for value in (secret, "private-password", "component-only"):
        assert value not in json.dumps(safe)


async def test_follows_cursors_and_rejects_loops():
    first = SimpleNamespace(next_cursor="next", tools=["a"])
    second = SimpleNamespace(next_cursor=None, tools=["b"])
    client = SimpleNamespace(list_tools=AsyncMock(side_effect=[first, second]))
    assert await mcp_cli._catalog(client) == ["a", "b"]
    client.list_tools = AsyncMock(return_value=first)
    with pytest.raises(PluginError, match="repeated"):
        await mcp_cli._catalog(client)


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "redirect"])
async def test_call_never_replayed_after_uncertain_result(
    tmp_path, monkeypatch, failure
):
    calls = []

    async def handler(request):
        assert "authorization" not in request.headers
        assert request.url.path == "/mcp"
        if request.method != "POST":
            return httpx2.Response(405)
        message = json.loads(request.content)
        method = message["method"]
        if method == "tools/call":
            calls.append(message["params"]["name"])
            if failure == "timeout":
                raise httpx2.ReadTimeout("sensitive diagnostic")
            if failure == "disconnect":
                raise httpx2.RemoteProtocolError("sensitive diagnostic")
            return httpx2.Response(307, headers={"location": "/mcp"})
        if method.startswith("notifications/"):
            return httpx2.Response(202)
        result = {
            "initialize": {
                "protocolVersion": "2025-11-25",
                "serverInfo": {"name": "test", "version": "1"},
                "capabilities": {"tools": {}},
            },
            "tools/list": {
                "tools": [{"name": "write", "inputSchema": {"type": "object"}}]
            },
        }.get(method)
        body = {"jsonrpc": "2.0", "id": message["id"]}
        if result is None:
            body["error"] = {"code": -32601, "message": "Unsupported"}
        else:
            body["result"] = result
        return httpx2.Response(200, json=body)

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx2.MockTransport(handler), **kwargs),
    )
    with pytest.raises(PluginError) as failure_result:
        await mcp_cli._exchange("http://127.0.0.1:8123/mcp", "", "call", "write", {}, 3)
    assert calls == ["write"]
    assert failure_result.value.code == "connection_error"
    assert failure_result.value.details == {"outcome_unknown": True}
    assert "sensitive" not in str(failure_result.value)


def _source(tmp_path, identifier):
    source = fixture_source(tmp_path, "alpha")
    module = source / "fixture/__init__.py"
    module.write_text(
        module.read_text()
        + f"""
from toolframe_sdk import Resource
plugin=plugin.model_copy(update={{"resources":(Resource(
    id={identifier!r},kind="mcp.tool",title="Echo",
    data={{"service":"alpha.service","method":"echo",
           "input_schema":{{"type":"object"}},"output_schema":{{"type":"object"}}}}
),)}})
"""
    )
    return source


async def test_cli_uses_public_mcp_and_rediscovers_after_catalog_reload(host, tmp_path):
    for source in (
        dependency_source("toolframe-sql-sqlite"),
        dependency_source("toolframe-mcp-auth"),
        dependency_source("toolframe-fastmcp"),
        str(_source(tmp_path, "first")),
    ):
        added = await operate(host, "add", source=source, enable=True)
        assert added["status"] == "succeeded", added.get("error")
    server = HttpServer(create_app(host, manage_lifespan=False))
    await server.start()
    host.write_endpoint(server.socket.getsockname()[1])

    async def command(*args, code=0, key=""):
        env = {k: v for k, v in os.environ.items() if k != "TOOLFRAME_MCP_KEY"}
        if key:
            env["TOOLFRAME_MCP_KEY"] = key
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "toolframe_core.cli",
            "--home",
            str(host.home),
            "mcp",
            *args,
            "--json",
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate(b"{}")
        assert host.token.encode() not in stdout + stderr
        assert not key or key.encode() not in stdout + stderr
        assert process.returncode == code, (stdout, stderr)
        return json.loads(stdout)

    try:
        assert [tool["name"] for tool in (await command("list"))["tools"]] == [
            "alpha__first"
        ]
        assert (await command("describe", "alpha__first"))["outputSchema"] == {
            "type": "object"
        }
        result = await command("call", "alpha__first", "--stdin")
        assert result["structuredContent"] == {"version": "old"} and result["content"]
        _source(tmp_path, "replacement")
        assert (await operate(host, "reload", id="alpha"))["status"] == "succeeded"
        assert [tool["name"] for tool in (await command("list"))["tools"]] == [
            "alpha__replacement"
        ]
        assert (await command("call", "alpha__first", "--stdin", code=4))["error"][
            "code"
        ] == "mcp_tool_unavailable"
        operator = Identity(local=True)
        manage = host.mcp_access.manage
        await manage(
            operator,
            "policy",
            {"mode": "protected", "expected_revision": host.config.revision},
        )
        assert (await command("list", code=4))["error"]["code"] == "mcp_authentication"
        assert not (await manage(operator, "list", {}))["keys"]
        issued = await manage(
            operator, "create", {"label": "Reader", "scopes": ["alpha.use"]}
        )
        assert (await command("list", key=issued["token"]))["tools"][0][
            "name"
        ] == "alpha__replacement"
        await manage(operator, "revoke", {"id": issued["key"]["id"]})
        assert (await command("list", key=issued["token"], code=4))["error"][
            "code"
        ] == "mcp_authentication"
    finally:
        await server.close()

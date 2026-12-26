"""A fresh Streamable HTTP session per command, independent of management access."""

import asyncio
import json
import logging
import math
import os
import re

from toolframe_sdk import PluginError

from .config import Application
from .network import client_host, http_url, loopback
from .redaction import redact, secret_values


def _endpoint(home):
    # Never send the key to a default port when the selected home is missing.
    try:
        endpoint = json.loads((home / ".toolframe/endpoint.json").read_text())
        app = Application(id="endpoint", host=endpoint["host"], port=endpoint["port"])
        host = client_host(app.host)
        if app.port and loopback(host):
            return http_url(host, app.port) + "/mcp"
    except OSError, ValueError, TypeError, KeyError:
        pass
    raise PluginError(
        "connection_error", "Start Core on a loopback or wildcard address in this home."
    )


def _auth_error():
    return PluginError(
        "mcp_authentication",
        "Set TOOLFRAME_MCP_KEY to a valid MCP bearer key for this application.",
    )


def _input(stream):
    try:
        value = json.load(stream)
        if isinstance(value, dict):
            json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
            return value
    except ValueError, RecursionError:
        pass
    raise PluginError("invalid_input", "Supply one JSON object on standard input.")


def _clean(value, secrets):
    # Credentials can also occur in dictionary keys. Component metadata stays
    # with the host, even when a tool returns text alongside it.
    if isinstance(value, dict):
        return {
            redact(k, secrets): _clean(v, secrets)
            for k, v in value.items()
            if k != "_meta"
        }
    if isinstance(value, list):
        return [_clean(v, secrets) for v in value]
    return value


def _descriptor(tool, secrets):
    wire = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
    return _clean(redact(wire, secrets), secrets)


def _result(result, secrets):
    wire = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    if result.is_error:
        for item in wire.get("content", []):
            try:
                detail = json.loads(item.get("text", ""))
            except ValueError:
                continue
            if isinstance(detail, dict) and detail.get("code") == "invalid_input":
                raise PluginError(
                    "invalid_input", "Arguments do not match the tool contract."
                )
        raise PluginError("mcp_tool_failed", "The MCP tool reported a failure.")
    # Some providers repeat structured data as a text block.
    secrets.update(secret_values(wire.get("structuredContent")))
    for block in wire.get("content", []):
        if block.get("type") == "text":
            try:
                secrets.update(secret_values(json.loads(block["text"])))
            except ValueError:
                pass
    return _clean(redact(wire, secrets), secrets)


async def _catalog(client):
    tools = []
    cursor = None
    seen = set()
    while True:
        page = await client.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.next_cursor
        if not cursor:
            return tools
        if cursor in seen:
            raise PluginError(
                "mcp_protocol_error", "The server repeated a tool catalog cursor."
            )
        seen.add(cursor)


def _causes(error):
    if isinstance(error, ExceptionGroup):
        for item in error.exceptions:
            yield from _causes(item)
    else:
        yield error


async def _exchange(url, key, action, name, arguments, timeout):
    try:
        import httpx2
        from mcp import Client, MCPError, types
        from mcp.client.streamable_http import streamable_http_client
    except ImportError:
        raise PluginError(
            "mcp_client_missing",
            "Install the matching toolframe-core[mcp] extra to use this command.",
        ) from None

    sent = False
    status = None

    async def check_request(request):
        nonlocal sent
        if str(request.url) != url:
            raise httpx2.RequestError("Unexpected MCP endpoint")
        if (
            request.method == "POST"
            and json.loads(request.content).get("method") == "tools/call"
        ):
            if sent:
                raise httpx2.RequestError("Refusing to replay tools/call")
            sent = True

    async def check_response(response):
        nonlocal status
        if response.request.method == "POST":
            status = response.status_code
        if response.is_redirect:
            raise httpx2.RequestError("MCP redirects are disabled")

    secrets = {key} if key else set()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        async with (
            asyncio.timeout(timeout),
            httpx2.AsyncClient(
                headers=headers,
                trust_env=False,
                timeout=timeout,
                follow_redirects=False,
                event_hooks={"request": [check_request], "response": [check_response]},
            ) as http,
            Client(streamable_http_client(url, http_client=http), cache=None) as client,
        ):
            tools = await _catalog(client)
            if action == "list":
                return {"tools": [_descriptor(tool, secrets) for tool in tools]}
            tool = next((t for t in tools if t.name == name), None)
            if tool is None:
                raise PluginError(
                    "mcp_tool_unavailable",
                    "The tool is absent or not permitted for this MCP identity.",
                )
            if action == "describe":
                return _descriptor(tool, secrets)
            secrets.update(secret_values(arguments, tool.input_schema))
            # The high-level call helper can repeat calls for input requests.
            # Use one session request even if the peer asks for another round.
            result = await client.session.call_tool(name, arguments)
            return _result(result, secrets)
    except Exception as error:  # noqa: BLE001 - suppress raw SDK and transport diagnostics
        causes = list(_causes(error))
        for exc in causes:
            if isinstance(exc, PluginError):
                raise exc from None
        if status in {401, 403}:
            raise _auth_error() from None
        rpc = next((exc for exc in causes if isinstance(exc, MCPError)), None)
        if rpc and rpc.code == types.INVALID_PARAMS:
            raise PluginError(
                "invalid_input", "The MCP server rejected the arguments."
            ) from None
        if (
            rpc
            and rpc.code not in {types.REQUEST_TIMEOUT, types.CONNECTION_CLOSED}
            and status == 200
            and sent
        ):
            raise PluginError(
                "mcp_tool_failed", "The server rejected the tool call."
            ) from None
        message = "Cannot complete the MCP request. Check the running application and provider."
        if sent:
            message = "The tool outcome is unknown. Check for committed changes before calling again."
        raise PluginError(
            "connection_error", message, {"outcome_unknown": sent}
        ) from None


def run(home, options, stdin):
    key = os.environ.get("TOOLFRAME_MCP_KEY", "")
    if key and not re.fullmatch(r"tf_mcp_[A-Za-z0-9_-]{43}", key):
        raise _auth_error()
    if not math.isfinite(options.timeout) or options.timeout <= 0:
        raise PluginError("invalid_input", "Supply a positive timeout in seconds.")
    arguments = _input(stdin) if options.action == "call" else None
    url = _endpoint(home)
    # SDK transport diagnostics may contain request bodies and session headers.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(
            _exchange(
                url,
                key,
                options.action,
                getattr(options, "name", None),
                arguments,
                options.timeout,
            )
        )
    finally:
        logging.disable(previous)

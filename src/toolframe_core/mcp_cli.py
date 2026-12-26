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


def _clean_text(text, secrets):
    # Parse the original block. Matching credentials in serialized JSON can
    # consume closing quotes and leave the rest of the document unprotected.
    try:
        document = json.loads(text)
    except ValueError, RecursionError:
        document = None
    if isinstance(document, (dict, list)) and text not in secrets:
        clean = _clean(document, secrets | secret_values(document))
        return text if clean == document else json.dumps(clean, ensure_ascii=False)
    return redact(text, secrets, field="message")


def _clean(value, secrets):
    def visit(raw, safe, field=None):
        if field == "text" and isinstance(raw, str):
            return _clean_text(raw, secrets)
        if isinstance(safe, dict):
            return {
                redact(k, secrets): visit(raw[k], v, k)
                for k, v in safe.items()
                if k != "_meta"
            }
        if isinstance(safe, list):
            return [visit(a, b) for a, b in zip(raw, safe, strict=True)]
        return safe

    return visit(value, redact(value, secrets))


def _wire(model, secrets, *, include=None):
    wire = model.model_dump(
        mode="json", by_alias=True, exclude_none=True, include=include
    )
    return _clean(wire, secrets)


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
    return _clean(wire, secrets)


async def _catalog(client, field="tools"):
    fetch = getattr(client, f"list_{field}")
    items = []
    cursor = None
    seen = set()
    while True:
        page = await fetch(cursor=cursor)
        items.extend(getattr(page, field))
        cursor = page.next_cursor
        if not cursor:
            return items
        if cursor in seen:
            raise PluginError(
                "mcp_protocol_error", "The server repeated a catalog cursor."
            )
        seen.add(cursor)


def _unsupported():
    return PluginError(
        "mcp_unsupported", "The server does not support this MCP method."
    )


async def _request(client, action, name, arguments, secrets):
    if action.startswith("resources/"):
        if client.server_capabilities.resources is None:
            raise _unsupported()
        if action == "resources/read":
            # An expanded template URI need not appear in resources/list.
            result = await client.session.read_resource(name)
            return _wire(result, secrets, include={"contents"})
        if action == "resources/templates/list":
            templates = await _catalog(client, "resource_templates")
            return {"resourceTemplates": [_wire(t, secrets) for t in templates]}
        resources = await _catalog(client, "resources")
        return {"resources": [_wire(r, secrets) for r in resources]}

    if action.startswith("prompts/"):
        if client.server_capabilities.prompts is None:
            raise _unsupported()
        prompts = await _catalog(client, "prompts")
        if action == "prompts/list":
            return {"prompts": [_wire(p, secrets) for p in prompts]}
        prompt = next((p for p in prompts if p.name == name), None)
        if prompt is None:
            raise PluginError(
                "mcp_prompt_unavailable",
                "The prompt is absent or not permitted for this MCP identity.",
            )
        declared = prompt.arguments or []
        if arguments.keys() - {a.name for a in declared} or any(
            a.required and a.name not in arguments for a in declared
        ):
            raise PluginError(
                "invalid_input", "Arguments do not match the prompt contract."
            )
        secrets.update(secret_values(arguments))
        result = await client.session.get_prompt(name, arguments)
        return _wire(result, secrets, include={"description", "messages"})

    tools = await _catalog(client)
    if action == "list":
        return {"tools": [_wire(tool, secrets) for tool in tools]}
    tool = next((t for t in tools if t.name == name), None)
    if tool is None:
        raise PluginError(
            "mcp_tool_unavailable",
            "The tool is absent or not permitted for this MCP identity.",
        )
    if action == "describe":
        return _wire(tool, secrets)
    secrets.update(secret_values(arguments, tool.input_schema))
    # Session methods send one request even if the peer asks for more input.
    return _result(await client.session.call_tool(name, arguments), secrets)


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

    sent = None
    status = None

    async def check_request(request):
        nonlocal sent
        if str(request.url) != url:
            raise httpx2.RequestError("Unexpected MCP endpoint")
        if request.method == "POST":
            method = json.loads(request.content).get("method")
            if method in {"tools/call", "resources/read", "prompts/get"}:
                if sent:
                    raise httpx2.RequestError("Refusing to replay an MCP request")
                sent = method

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
            return await _request(client, action, name, arguments, secrets)
    except Exception as error:  # noqa: BLE001 - suppress raw SDK and transport diagnostics
        causes = list(_causes(error))
        for exc in causes:
            if isinstance(exc, PluginError):
                raise exc from None
        if status in {401, 403}:
            raise _auth_error() from None
        rpc = next((exc for exc in causes if isinstance(exc, MCPError)), None)
        catalog_request = action.startswith(("resources/", "prompts/"))
        if catalog_request and rpc and rpc.code == types.METHOD_NOT_FOUND:
            raise _unsupported() from None
        if rpc and rpc.code == -32002 and action == "resources/read":
            raise PluginError(
                "mcp_resource_unavailable",
                "The resource is absent or not permitted for this MCP identity.",
            ) from None
        if rpc and rpc.code == types.INVALID_PARAMS:
            raise PluginError(
                "invalid_input", "The MCP server rejected the arguments."
            ) from None
        if (
            rpc
            and rpc.code not in {types.REQUEST_TIMEOUT, types.CONNECTION_CLOSED}
            and status == 200
            and (catalog_request or sent == "tools/call")
        ):
            if sent == "tools/call":
                raise PluginError(
                    "mcp_tool_failed", "The server rejected the tool call."
                ) from None
            raise PluginError(
                "mcp_protocol_error", "The server rejected the MCP request."
            ) from None
        message = "Cannot complete the MCP request. Check the running application and provider."
        if sent == "tools/call":
            message = "The tool outcome is unknown. Check for committed changes before calling again."
        raise PluginError(
            "connection_error", message, {"outcome_unknown": sent == "tools/call"}
        ) from None


def run(home, options, stdin):
    key = os.environ.get("TOOLFRAME_MCP_KEY", "")
    if key and not re.fullmatch(r"tf_mcp_[A-Za-z0-9_-]{43}", key):
        raise _auth_error()
    if not math.isfinite(options.timeout) or options.timeout <= 0:
        raise PluginError("invalid_input", "Supply a positive timeout in seconds.")
    arguments = _input(stdin) if options.action in {"call", "prompts/get"} else None
    if options.action == "prompts/get" and any(
        not isinstance(value, str) for value in arguments.values()
    ):
        raise PluginError("invalid_input", "Prompt arguments must be JSON strings.")
    if options.action == "resources/read" and not re.fullmatch(
        r"[A-Za-z][A-Za-z0-9+.-]*:[^\s{}]+", options.name
    ):
        raise PluginError("invalid_input", "Supply a concrete resource URI.")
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

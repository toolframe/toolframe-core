"""Run the CLI with an official MCP client against a loopback JSON-RPC peer."""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from toolframe_core import cli


@pytest.fixture
def peer(tmp_path, monkeypatch, capsys):
    key = "tf_mcp_" + "x" * 43
    monkeypatch.setenv("TOOLFRAME_MCP_KEY", key)
    endpoint = tmp_path / ".toolframe/endpoint.json"
    endpoint.parent.mkdir()
    state = SimpleNamespace(
        capabilities={"resources": {}, "prompts": {}},
        replies={},
        requests=[],
        release=Event(),
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_error(405)

        def do_POST(self):
            assert self.path == "/mcp"
            assert self.headers.get("Authorization") == "Bearer " + key
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            if method.startswith("notifications/"):
                self.send_response(202)
                self.end_headers()
                return
            status = 200
            response = {"jsonrpc": "2.0", "id": request["id"]}
            if method == "initialize":
                reply = {
                    "protocolVersion": "2025-11-25",
                    "serverInfo": {"name": "fixture", "version": "1"},
                    "capabilities": state.capabilities,
                }
            elif method == "server/discover":
                reply = -32601
            else:
                params = request.get("params", {})
                state.requests.append((method, params))
                reply = state.replies.get(method, -32601)
                if callable(reply):
                    reply = reply(params)
            if reply == "timeout":
                state.release.wait(5)
                return
            if reply == "disconnect":
                self.close_connection = True
                return
            if reply == "forbidden":
                status, reply = 403, -32002
            if isinstance(reply, int):
                response["error"] = {"code": reply, "message": "private-error " + key}
            else:
                response["result"] = reply
            data = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def invoke(*args, body="{}", code=0):
        monkeypatch.setattr(sys, "stdin", StringIO(body))
        result = cli.main(["mcp", "--json", *args, "--home", str(tmp_path)])
        output = capsys.readouterr()
        assert result == code
        assert not output.err and key not in output.out
        for private in (
            "private-error",
            "private-input",
            "private-meta",
            "private-data",
        ):
            assert private not in output.out
        assert not (endpoint.parent / "management.token").exists()
        return json.loads(output.out)

    state.invoke = invoke
    state.key = key
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        endpoint.write_text(
            json.dumps({"host": "127.0.0.1", "port": server.server_port})
        )
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield state
        finally:
            state.release.set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    ("command", "method", "field", "item"),
    [
        (["resource", "list"], "resources/list", "resources", {"uri": "file:///a"}),
        (
            ["resource", "templates"],
            "resources/templates/list",
            "resourceTemplates",
            {"uriTemplate": "books://shelf/{id}"},
        ),
        (["prompt", "list"], "prompts/list", "prompts", {}),
    ],
)
def test_catalog_pagination_and_empty_result(peer, command, method, field, item):
    def page(params):
        if params.get("cursor") == "next":
            return {field: [{"name": "second", **item}]}
        return {
            field: [{"name": "first", "_meta": {"id": "private-meta"}, **item}],
            "nextCursor": "next",
        }

    peer.replies[method] = page
    result = peer.invoke(command[0], "--timeout", "5", command[1])
    assert list(result) == [field]
    assert [entry["name"] for entry in result[field]] == ["first", "second"]
    assert all(result[field][0][k] == v for k, v in item.items())
    assert [m for m, _ in peer.requests] == [method, method]
    peer.replies[method] = {field: []}
    assert peer.invoke(*command) == {field: []}
    peer.replies[method] = {field: [], "nextCursor": "loop"}
    assert peer.invoke(*command, code=4)["error"]["code"] == "mcp_protocol_error"


def test_read_expanded_uri_without_listing_preserves_text_blob_and_mime(peer):
    uri = "books://shelf/A%20B?edition=2"
    peer.replies["resources/read"] = {
        "contents": [
            {"uri": uri, "mimeType": "text/plain", "text": "你好\n🌙"},
            {"uri": uri, "mimeType": "application/octet-stream", "blob": "AP8="},
            {"uri": uri, "text": peer.key, "_meta": {"note": "private-meta"}},
            {
                "uri": uri,
                "text": '{"password":"private-data","echo":"private-data","_meta":"private-meta"}',
            },
            {"uri": uri, "text": '{ "note" : "preserve original spacing" }'},
        ],
        "_meta": {"hidden": "private-meta"},
    }
    result = peer.invoke("resource", "read", uri, "--timeout", "2")
    assert set(result) == {"contents"}
    assert [(m, p["uri"]) for m, p in peer.requests] == [("resources/read", uri)]
    assert result["contents"][:2] == peer.replies["resources/read"]["contents"][:2]
    assert result["contents"][2]["text"] == "[REDACTED]"
    assert json.loads(result["contents"][3]["text"]) == {
        "password": "[REDACTED]",
        "echo": "[REDACTED]",
    }
    assert (
        result["contents"][4]["text"]
        == peer.replies["resources/read"]["contents"][4]["text"]
    )


def test_redact_embedded_json_before_matching_url_credentials(peer):
    uri = "books://shelf/4"
    document = {
        "link": "https://example.org/?token=private-query",
        "password": "private-data",
        "_meta": "private-meta",
    }
    peer.replies["resources/read"] = {
        "contents": [{"uri": uri, "text": json.dumps(document)}]
    }
    result = peer.invoke("resource", "read", uri)
    assert json.loads(result["contents"][0]["text"]) == {
        "link": "https://example.org/?token=[REDACTED]",
        "password": "[REDACTED]",
    }


def test_prompt_checks_the_visible_descriptor_and_preserves_messages(peer):
    peer.replies["prompts/list"] = lambda params: (
        {
            "prompts": [
                {
                    "name": "discuss",
                    "arguments": [
                        {"name": "topic", "required": True},
                        {"name": "password"},
                    ],
                }
            ]
        }
        if params.get("cursor")
        else {"prompts": [], "nextCursor": "second"}
    )
    peer.replies["prompts/get"] = {
        "description": "Discussion",
        "messages": [
            {"role": "user", "content": {"type": "text", "text": "Topic: 你好"}},
            {
                "role": "assistant",
                "content": {
                    "type": "text",
                    "text": "Echo private-input",
                    "_meta": {"note": "private-meta"},
                },
            },
        ],
        "_meta": {"test": "private-meta"},
    }
    args = {"topic": "你好", "password": "private-input"}
    result = peer.invoke("prompt", "get", "discuss", "--stdin", body=json.dumps(args))
    assert set(result) == {"description", "messages"}
    assert result["description"] == "Discussion"
    assert result["messages"][0] == peer.replies["prompts/get"]["messages"][0]
    assert result["messages"][1]["content"]["text"] == "Echo [REDACTED]"
    assert peer.requests[-1][1]["arguments"] == args
    for body in ("{}", '{"topic":"test","unexpected":"private-input"}'):
        error = peer.invoke("prompt", "get", "discuss", "--stdin", body=body, code=2)
        assert error["error"]["code"] == "invalid_input"
    assert (
        peer.invoke("prompt", "get", "hidden", "--stdin", code=4)["error"]["code"]
        == "mcp_prompt_unavailable"
    )
    assert sum(m == "prompts/get" for m, _ in peer.requests) == 1


def test_prompt_without_arguments_accepts_empty_object(peer):
    peer.replies["prompts/list"] = {"prompts": [{"name": "empty"}]}
    peer.replies["prompts/get"] = {"messages": []}
    assert peer.invoke("prompt", "get", "empty", "--stdin") == {"messages": []}


@pytest.mark.parametrize(
    "body",
    ["[]", "null", '{"x":1}', '{"x":true}', '{"x":{}}', '{"x":null}', '{"x":[]}', "{"],
)
def test_prompt_requires_string_arguments_before_connecting(peer, body):
    assert (
        peer.invoke("prompt", "get", "empty", "--stdin", body=body, code=2)["error"][
            "code"
        ]
        == "invalid_input"
    )
    assert not peer.requests


@pytest.mark.parametrize(
    "reply,error", [("timeout", "connection_error"), (-32603, "mcp_protocol_error")]
)
def test_prompt_error_does_not_replay_or_reveal_server_details(peer, reply, error):
    peer.replies["prompts/list"] = {"prompts": [{"name": "empty"}]}
    peer.replies["prompts/get"] = reply
    result = peer.invoke("prompt", "get", "empty", "--stdin", "--timeout", "1", code=4)
    assert result["error"]["code"] == error
    assert [m for m, _ in peer.requests] == ["prompts/list", "prompts/get"]


def test_read_needs_a_concrete_uri_and_positive_timeout(peer):
    for args in (
        ("books://shelf/{id}",),
        ("shelf",),
        ("books://shelf/1", "--timeout", "0"),
    ):
        assert (
            peer.invoke("resource", "read", *args, code=2)["error"]["code"]
            == "invalid_input"
        )
    assert not peer.requests


@pytest.mark.parametrize(
    ("reply", "code", "error"),
    [
        (-32002, 4, "mcp_resource_unavailable"),
        (-32602, 2, "invalid_input"),
        (-32603, 4, "mcp_protocol_error"),
        ("forbidden", 4, "mcp_authentication"),
        ("disconnect", 4, "connection_error"),
    ],
)
def test_resource_errors_are_sanitized_and_not_retried(peer, reply, code, error):
    peer.replies["resources/read"] = reply
    result = peer.invoke("resource", "read", "books://shelf/4", code=code)
    assert result["error"]["code"] == error
    assert [m for m, _ in peer.requests] == ["resources/read"]


def test_distinguish_unsupported_methods_from_empty_catalogs(peer):
    assert (
        peer.invoke("resource", "templates", code=4)["error"]["code"]
        == "mcp_unsupported"
    )
    assert [m for m, _ in peer.requests] == ["resources/templates/list"]
    peer.capabilities.clear()
    peer.requests.clear()
    for args in (("resource", "list"), ("resource", "templates"), ("prompt", "list")):
        assert peer.invoke(*args, code=4)["error"]["code"] == "mcp_unsupported"
    assert not peer.requests


def test_rejected_tool_call_keeps_its_original_failure_code(peer):
    peer.capabilities["tools"] = {}
    peer.replies["tools/list"] = {
        "tools": [{"name": "write", "inputSchema": {"type": "object"}}]
    }
    peer.replies["tools/call"] = -32601
    result = peer.invoke("call", "write", "--stdin", code=4)
    assert result["error"]["code"] == "mcp_tool_failed"
    assert [m for m, _ in peer.requests] == ["tools/list", "tools/call"]

"""Exercise the selected graph and callbacks without loading a server implementation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from toolframe_sdk import PluginError, Principal

from toolframe_core.graph import Graph
from toolframe_core.mcp_access import McpAccess, McpRequest

pytest.importorskip(
    "toolframe_sdk.mcp", reason="Extended descriptors require SDK 0.4.4"
)


def candidate(*, content="html", text="Discuss {topic}", read_only=True):
    scope = "notes.read"
    return {
        "definition": {
            "id": "notes",
            "factory": "notes:Plugin",
            "authorization": {
                "scopes": {k: {"title": "Permission"} for k in (scope, "notes.ui")}
            },
            "services": {
                "records": {
                    "methods": {
                        "list": {
                            "audience": "business",
                            "required_scopes": [scope],
                            "read_only": read_only,
                        }
                    }
                }
            },
            "resources": [
                {
                    "kind": "mcp.tool",
                    "id": "list",
                    "data": {
                        "service": "records",
                        "method": "list",
                        "ui_uri": "ui://notes/main",
                    },
                },
                {
                    "kind": "mcp.resource",
                    "id": "view",
                    "required_scopes": ["notes.ui"],
                    "data": {
                        "name": "view",
                        "description": "View",
                        "uri": "ui://notes/main",
                        "mime_type": "text/html;profile=mcp-app",
                        "path": "index.html",
                    },
                },
                {
                    "kind": "mcp.resource",
                    "id": "summary",
                    "data": {
                        "name": "summary",
                        "description": "Summary",
                        "uri": "notes://list/summary",
                        "mime_type": "text/plain",
                        "service": "records",
                        "method": "list",
                    },
                },
                {
                    "kind": "mcp.prompt",
                    "id": "review",
                    "required_scopes": [scope],
                    "data": {
                        "name": "review",
                        "description": "Review",
                        "arguments": [
                            {"name": "topic", "required": True, "description": "Topic"}
                        ],
                        "messages": [{"role": "user", "text": text}],
                    },
                },
            ],
        },
        "mcp_assets": {"view": content},
    }


def graph(**kwargs):
    return Graph(
        {
            "notes": candidate(**kwargs),
            "gateway": {
                "definition": {
                    "id": "gateway",
                    "factory": "gateway:Provider",
                    "authorization": {},
                    "kind": "provider",
                    "provider_kind": "mcp",
                }
            },
        },
        {},
    )


def test_only_descriptor_changes_replace_the_provider():
    original = graph()
    assert original.affected(graph(), {"notes"}) == {"notes"}
    for target in [graph(content="new"), graph(text="Explain {topic}")]:
        assert original.affected(target, {"notes"}) == {"notes", "gateway"}
    assert original.affected(
        Graph({"gateway": original.candidates["gateway"]}, {}), {"notes"}
    ) == {"notes", "gateway"}
    with pytest.raises(PluginError, match="read-only"):
        graph(read_only=False)


def test_ambiguous_catalog_and_old_provider_fail_before_publication():
    other = {
        "definition": {
            "id": "more",
            "factory": "more:P",
            "authorization": {},
            "resources": [
                {
                    "kind": "mcp.resource",
                    "id": "other",
                    "data": {
                        "name": "other",
                        "description": "Other",
                        "uri": "notes://list/summary",
                        "mime_type": "text/plain",
                        "path": "other.txt",
                    },
                }
            ],
        },
        "mcp_assets": {"other": "data"},
    }
    with pytest.raises(PluginError, match="Duplicate MCP resource URI"):
        Graph({"notes": candidate(), "more": other}, {})
    resources = graph().resources()
    with pytest.raises(PluginError, match="does not support"):
        McpAccess.check_provider(resources, {"epoch": "e"})
    McpAccess.check_provider(resources, {"mcp_contract": 1})
    bad = candidate()
    bad["definition"]["resources"][2]["data"]["method"] = "unknown"
    with pytest.raises(PluginError, match="business method"):
        Graph({"notes": bad}, {})


def test_explicit_target_and_unavailable_optional_dependency():
    notes = candidate()
    external = notes["definition"]["resources"][2]["data"]
    external["service"] = "external"
    with pytest.raises(PluginError, match="undeclared service"):
        Graph({"notes": notes}, {})
    notes["definition"]["requires"] = {
        "records": {"service": "external", "optional": True}
    }
    key = "notes/mcp.resource/summary"
    assert not Graph({"notes": notes}, {}).mcp_available(key, lambda _: True)
    service = {
        "methods": {
            "list": {
                "audience": "business",
                "read_only": True,
                "required_scopes": ["other.read"],
            }
        }
    }
    other = {
        "definition": {
            "id": "other",
            "factory": "other:P",
            "services": {"external": service},
            "authorization": {"scopes": {"other.read": {"title": "Read"}}},
        }
    }
    selected = Graph({"notes": notes, "other": other}, {"notes/records": "other"})
    assert selected.mcp_targets[key] == "other"
    assert selected.mcp_scopes[key] == ("other.read",)
    service["methods"]["list"]["read_only"] = False
    with pytest.raises(PluginError, match="read-only"):
        Graph({"notes": notes, "other": other}, {})


async def test_static_and_dynamic_callbacks_use_the_active_principal_and_generation():
    provider = SimpleNamespace(name="gateway", epoch="e")
    selected = graph()
    root = SimpleNamespace(read_only=False)
    host = SimpleNamespace(
        graph=selected,
        epoch="e",
        runtimes={"gateway": provider, "notes": SimpleNamespace(generation="g")},
        access=SimpleNamespace(catalog=dict),
        healthy_runtime=lambda _: True,
        composition=SimpleNamespace(
            application=SimpleNamespace(id="app"),
            mcp_access=SimpleNamespace(mode="protected", auth_provider="keys"),
        ),
        invoke=AsyncMock(return_value="text"),
        begin_root=lambda *a, **kw: root,
        end_root=AsyncMock(),
    )
    access = McpAccess(host)
    access.published = {item.key: item for item in selected.resources({"notes": "g"})}
    access.requests["ref"] = McpRequest(provider, "protected", "keys", "reader")

    def grant(*scopes):
        actor = Principal(kind="mcp_key", credential_id="reader", scopes=scopes)
        access.auth = AsyncMock(return_value={"principal": actor.model_dump()})

    grant("notes.read")
    visible = (await access.presentation(provider, "ref", "e"))["resources"]
    assert set(visible) == {"notes/mcp.resource/summary", "notes/mcp.prompt/review"}
    request = {
        "epoch": "e",
        "access_context": "ref",
        "key": "notes/mcp.resource/view",
        "method": None,
    }
    with pytest.raises(PluginError, match="permissions"):
        await access.call(provider, request)
    grant("notes.read", "notes.ui")
    assert len((await access.presentation(provider, "ref"))["resources"]) == 4
    assert await access.call(provider, request) == "html"
    assert await access.call(
        provider, request | {"key": "notes/mcp.prompt/review", "params": {"topic": "x"}}
    ) == [{"role": "user", "text": "Discuss x"}]
    for change in (
        {"method": "write"},
        {"epoch": "old"},
        {"key": "notes/dashboard.page/main"},
        {"access_context": "forged"},
        {"params": {"url": "file://x"}},
    ):
        with pytest.raises(PluginError):
            await access.call(provider, request | change)
    host.invoke.assert_not_called()
    assert (
        await access.call(
            provider, request | {"key": "notes/mcp.resource/summary", "method": "list"}
        )
        == "text"
    )
    assert root.read_only
    host.end_root.assert_awaited_once_with(root)
    host.runtimes["notes"].generation = "new"
    with pytest.raises(PluginError):
        await access.call(provider, request)
    host.runtimes["gateway"] = SimpleNamespace(name="gateway", epoch="e")
    with pytest.raises(PluginError):
        await access.presentation(provider, "ref")


async def test_legacy_preflight_declines_extended_descriptors_before_worker_decoding(
    tmp_path, monkeypatch
):
    from toolframe_core.host import Host, WorkerProcess

    worker = SimpleNamespace(
        request=AsyncMock(side_effect=[{}, {"runtime": "ready"}]),
        close=AsyncMock(),
    )
    monkeypatch.setattr(WorkerProcess, "start", AsyncMock(return_value=worker))
    host = SimpleNamespace(home=tmp_path, mcp_access=McpAccess(None))
    provider = {
        "environment": {"python": "python"},
        "entrypoint": "legacy:plugin",
        "definition": {"provider_kind": "mcp"},
        "config": {},
    }
    with pytest.raises(PluginError, match="does not support") as failure:
        await Host.prepare_provider(host, provider, graph().resources())
    assert failure.value.code == "unsupported_resource"
    assert [call.args[0] for call in worker.request.await_args_list] == [
        "runtime.describe",
        "runtime.activate",
    ]
    worker.close.assert_awaited_once_with(activated=True)


def template_owner(uri="notes://item/{id}", **overrides):
    result = candidate()
    result["definition"]["resources"] = [
        {
            "kind": "mcp.resource_template",
            "id": "entry",
            "required_scopes": ["notes.ui"],
            "data": {
                "uri_template": uri,
                "name": "entry",
                "description": "One note",
                "mime_type": "text/plain",
                "service": "records",
                "method": "list",
                **overrides,
            },
        }
    ]
    return result


def test_templates_check_target_capability_and_cross_plugin_conflicts():
    item = template_owner()
    target = item["definition"]["services"]["records"]["methods"]["list"]
    target["read_only"] = False
    with pytest.raises(PluginError, match="read-only"):
        Graph({"notes": item}, {})
    target.update(audience="internal", required_scopes=(), read_only=True)
    with pytest.raises(PluginError, match="business"):
        Graph({"notes": item}, {})

    item = template_owner()
    entries = Graph({"notes": item}, {}).resources()
    with pytest.raises(PluginError, match="template"):
        McpAccess.check_provider(entries, {"mcp_contract": 1})
    McpAccess.check_provider(
        entries, {"mcp_contract": 1, "mcp_resource_templates": True}
    )
    optional = template_owner(service="unbound")
    optional["definition"]["requires"] = {
        "link": {"service": "unbound", "optional": True}
    }
    assert not Graph({"notes": optional}, {}).mcp_available(
        "notes/mcp.resource_template/entry", lambda _: True
    )
    for data in [
        {
            "uri_template": "notes://item/{other}",
            "service": "records",
            "method": "list",
        },
        {"uri": "notes://item/123", "path": "data.txt"},
    ]:
        other = template_owner()
        definition = other["definition"]
        definition.update(
            id="other", authorization={"scopes": {"other.read": {"title": "Read"}}}
        )
        definition["services"]["records"]["methods"]["list"]["required_scopes"] = [
            "other.read"
        ]
        (resource,) = definition["resources"]
        resource["required_scopes"] = []
        resource["data"] = {
            "name": "other",
            "description": "Notes",
            "mime_type": "text/plain",
            **data,
        }
        if "path" in data:
            resource["kind"] = "mcp.resource"
            other["mcp_assets"] = {"entry": "data"}
        with pytest.raises(PluginError, match="overlap"):
            Graph({"notes": item, "other": other}, {})


async def test_core_rebinds_template_after_live_authorization():
    provider = SimpleNamespace(name="gateway", epoch="e")
    selected = Graph(
        {"gateway": graph().candidates["gateway"], "notes": template_owner()}, {}
    )
    root = SimpleNamespace(read_only=False)
    host = SimpleNamespace(
        graph=selected,
        epoch="e",
        runtimes={"gateway": provider, "notes": SimpleNamespace(generation="g")},
        access=SimpleNamespace(catalog=dict),
        healthy_runtime=lambda _: True,
        composition=SimpleNamespace(
            application=SimpleNamespace(id="app"),
            mcp_access=SimpleNamespace(mode="protected", auth_provider="keys"),
        ),
        invoke=AsyncMock(return_value="text"),
        begin_root=lambda *a, **kw: root,
        end_root=AsyncMock(),
    )
    access = McpAccess(host)
    access.published = {item.key: item for item in selected.resources({"notes": "g"})}
    access.requests["ref"] = McpRequest(provider, "protected", "keys", "reader")
    key = "notes/mcp.resource_template/entry"
    request = {
        "epoch": "e",
        "access_context": "ref",
        "key": key,
        "method": "list",
        "params": {"uri": "notes://item/%E7%AD%86%201"},
    }

    def grant(*scopes):
        principal = Principal(kind="mcp_key", credential_id="reader", scopes=scopes)
        access.auth = AsyncMock(return_value={"principal": principal.model_dump()})

    for scopes in [("notes.read",), ("notes.ui",)]:
        grant(*scopes)
        assert not (await access.presentation(provider, "ref"))["resources"]
        with pytest.raises(PluginError):
            await access.call(provider, request)
    grant("notes.read", "notes.ui")
    assert (await access.presentation(provider, "ref"))["resources"] == [key]
    for payload in [
        {},
        {"id": "raw"},
        {"uri": "notes://item/x", "id": "forged"},
        {"uri": "notes://other/x"},
        {"uri": "notes://item/%2f"},
        {"uri": None},
        [],
    ]:
        with pytest.raises(PluginError):
            await access.call(provider, request | {"params": payload})
    host.invoke.assert_not_called()
    assert await access.call(provider, request) == "text"
    host.invoke.assert_awaited_once_with(
        root, "notes", "records", "list", {"id": "筆 1"}
    )
    assert root.read_only
    host.healthy_runtime = lambda name: name != "notes"
    assert not (await access.presentation(provider, "ref"))["resources"]
    with pytest.raises(PluginError):
        await access.call(provider, request)
    assert host.invoke.await_count == 1


def test_live_catalog_retains_only_an_unchanged_capable_provider():
    earlier, later = graph(), graph(text="A new {topic}")
    assert earlier.affected(later, {"notes"}) == {"notes", "gateway"}
    assert earlier.affected(later, {"notes"}, live_mcp=True) == {"notes"}
    assert earlier.affected(later, {"gateway", "notes"}, live_mcp=True) == {
        "notes",
        "gateway",
    }
    without = Graph({"notes": candidate()}, {})
    assert earlier.affected(without, {"gateway"}, live_mcp=True) == {"gateway"}


async def test_only_the_admitted_live_provider_gets_a_matching_publication_signal():
    runtime = SimpleNamespace(
        name="gateway", epoch="old", health={}, worker=AsyncMock()
    )
    host = SimpleNamespace(
        graph=graph(),
        runtimes={"gateway": runtime},
        epoch="current",
        healthy_runtime=lambda _: True,
        log=SimpleNamespace(warning=lambda *_: None),
    )
    access = McpAccess(host)
    await access.announce()
    runtime.health["mcp_list_changed"] = True
    await access.announce()
    runtime.worker.request.assert_not_called()
    runtime.epoch = "current"
    await access.announce()
    runtime.worker.request.assert_awaited_once_with(
        "provider.published", {"epoch": "current"}, timeout=1
    )
    host.healthy_runtime = lambda _: False
    await access.announce()
    assert runtime.worker.request.await_count == 1


async def test_announcement_timeout_never_rolls_back_selection():
    runtime = SimpleNamespace(
        name="gateway",
        epoch="e",
        health={"mcp_list_changed": True},
        worker=SimpleNamespace(request=AsyncMock(side_effect=TimeoutError)),
    )
    host = SimpleNamespace(
        graph=graph(),
        runtimes={"gateway": runtime},
        epoch="e",
        healthy_runtime=lambda _: True,
        log=SimpleNamespace(warning=lambda *_: None),
    )
    await McpAccess(host).announce()
    runtime.worker.request.assert_awaited_once()
    assert runtime.epoch == host.epoch == "e"

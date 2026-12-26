"""MCP-only admission. Protected MCP never inherits Dashboard public fallback."""

import asyncio
import math
import secrets
import time
from dataclasses import dataclass

from toolframe_sdk import PluginError, Principal


@dataclass(frozen=True)
class McpRequest:
    runtime: object
    mode: str
    auth_provider: str
    credential_id: str | None


class McpAccess:
    def __init__(self, host):
        self.host = host
        self.published = {}
        self.requests: dict[str, McpRequest] = {}

    def status(self):
        policy = self.host.composition.mcp_access
        definition = self.host.graph.definitions.get(policy.auth_provider)
        available = bool(
            definition
            and definition.provider_kind == "mcp-auth"
            and self.host.healthy_runtime(policy.auth_provider)
        )
        return {
            "configured": policy.mode,
            "mode": "unavailable"
            if policy.mode == "protected" and not available
            else policy.mode,
            "auth_provider": policy.auth_provider,
            "provider_available": available,
        }

    async def auth(self, method, params, *, principal=None):
        name = self.host.composition.mcp_access.auth_provider
        definition = self.host.graph.definitions.get(name)
        if (
            not definition
            or definition.provider_kind != "mcp-auth"
            or not self.host.healthy_runtime(name)
        ):
            raise PluginError(
                "auth_unavailable", "MCP authentication provider is unavailable"
            )
        try:
            if method in {"verify", "resolve"}:
                origin = self.host.composition.application.public_url
                params = {**params, "resource": origin + "/mcp" if origin else None}
            result = await self.host.call_service(
                name, "toolframe.mcp-auth", method, params, principal=principal
            )
            if not isinstance(result, dict):
                raise TypeError("Invalid MCP auth result")
            if method in {"verify", "resolve"}:
                actor = Principal.model_validate(result["principal"])
                if (
                    actor.kind not in {"mcp_key", "delegated"}
                    or not actor.credential_id
                    or actor.all_business
                    or any(s.startswith("system.") for s in actor.scopes)
                    or any(
                        self.host.access.catalog().get(s, {}).get("category")
                        == "system"
                        for s in actor.scopes
                    )
                ):
                    raise ValueError("Invalid MCP principal")
                if actor.kind == "delegated" and (
                    not all(
                        (actor.user_id, actor.client_id, actor.grant_id, actor.resource)
                    )
                    or actor.resource != params["resource"]
                    or actor.expires_at is None
                ):
                    raise ValueError("Invalid delegated MCP principal")
                if actor.expires_at is not None:
                    if not math.isfinite(actor.expires_at):
                        raise ValueError("Invalid MCP expiry")
                    if actor.expires_at <= time.time():
                        raise PluginError(
                            "invalid_credentials", "Invalid or expired MCP key"
                        )
            return result
        except PluginError as error:
            if error.code in {
                "invalid_credentials",
                "invalid_request",
                "forbidden",
                "credential_missing",
                "rate_limited",
            }:
                raise
            raise PluginError(
                "auth_unavailable", "MCP authentication provider is unavailable"
            ) from None
        except Exception:  # noqa: BLE001 -- malformed decisions must close MCP access.
            raise PluginError(
                "auth_unavailable", "MCP authentication provider failed"
            ) from None

    async def register(self, runtime, headers):
        policy = self.host.composition.mcp_access
        values = headers.getlist("authorization")
        identifier = None
        if policy.mode == "protected":
            if not self.status()["provider_available"]:
                raise PluginError(
                    "auth_unavailable", "MCP authentication provider is unavailable"
                )
            if not values:
                raise PluginError(
                    "authentication_required", "An MCP bearer key is required"
                )
            if len(values) != 1:
                raise PluginError("invalid_credentials", "Supply one bearer credential")
            scheme, separator, token = values[0].partition(" ")
            if not separator or scheme.lower() != "bearer" or not token:
                raise PluginError("invalid_credentials", "Supply an MCP bearer key")
            result = await self.auth("verify", {"token": token})
            identifier = result["principal"]["credential_id"]
        if len(self.requests) >= 4096:
            raise PluginError("rate_limited", "Too many active MCP requests")
        reference = secrets.token_urlsafe(32)
        self.requests[reference] = McpRequest(
            runtime, policy.mode, policy.auth_provider, identifier
        )
        return reference

    def release(self, reference):
        self.requests.pop(reference, None)

    async def resolve(self, runtime, reference, *, scopes=(), activity=False):
        request = self.requests.get(reference) if isinstance(reference, str) else None
        policy = self.host.composition.mcp_access
        if (
            request is None
            or request.runtime is not runtime
            or self.host.runtimes.get(runtime.name) is not runtime
            or request.mode != policy.mode
            or request.auth_provider != policy.auth_provider
        ):
            raise PluginError(
                "authentication_required", "MCP request context is no longer valid"
            )
        if request.credential_id is None:
            if policy.mode != "public":
                raise PluginError(
                    "authentication_required", "An MCP bearer key is required"
                )
            actor = Principal(kind="public", all_business=True)
        else:
            result = await self.auth(
                "resolve",
                {
                    "id": request.credential_id,
                    "required_scopes": list(scopes),
                    "activity": activity,
                },
            )
            actor = Principal.model_validate(result["principal"])
            if actor.credential_id != request.credential_id:
                raise PluginError(
                    "auth_unavailable",
                    "MCP authentication returned an invalid identity",
                )
        if (
            self.requests.get(reference) is not request
            or self.host.composition.mcp_access != policy
            or self.host.runtimes.get(runtime.name) is not runtime
        ):
            raise PluginError("authentication_required", "MCP request context expired")
        if not actor.allows(scopes, self.host.access.catalog()):
            raise PluginError(
                "forbidden", "MCP key does not grant this tool's permissions"
            )
        return actor

    @staticmethod
    def check_provider(resources, health):
        advanced = any(
            item.resource.kind != "mcp.tool"
            or {"ui_uri", "result_format"} & item.resource.data.keys()
            for item in resources
        )
        if advanced and health.get("mcp_contract") != 1:
            raise PluginError(
                "unsupported_resource", "The MCP provider does not support this catalog"
            )

        if any(
            item.resource.kind == "mcp.resource_template" for item in resources
        ) and (health.get("mcp_resource_templates") is not True):
            raise PluginError(
                "unsupported_resource",
                "The MCP provider does not support resource templates",
            )

    def live_provider(self):
        name = self.host.graph.providers.get("mcp")
        runtime = self.host.runtimes.get(name)
        if (
            runtime
            and runtime.health.get("mcp_list_changed") is True
            and self.host.healthy_runtime(name)
        ):
            return runtime
        return None

    async def announce(self):
        """Signal admission without waiting for any HTTP client or business call."""
        runtime = self.live_provider()
        if not runtime or not runtime.epoch or runtime.epoch != self.host.epoch:
            return
        try:
            await runtime.worker.request(
                "provider.published", {"epoch": runtime.epoch}, timeout=1
            )
        except Exception:  # noqa: BLE001 - delivery hints cannot roll back admission
            self.host.log.warning("MCP catalog notification signal was unavailable")

    def check_epoch(self, runtime, epoch):
        if (
            not epoch
            or epoch != self.host.epoch
            or epoch != runtime.epoch
            or self.host.runtimes.get(runtime.name) is not runtime
            or self.host.graph.providers.get("mcp") != runtime.name
        ):
            raise PluginError("stale_catalog", "MCP catalog is no longer active")

    async def presentation(self, runtime, reference, epoch=None):
        # Original providers send no epoch. The request still belongs to this worker.
        selected = runtime.epoch if epoch is None else epoch
        actor = await self.resolve(runtime, reference)
        self.check_epoch(runtime, selected)
        graph = self.host.graph
        catalog = self.host.access.catalog()
        visible = [
            key
            for key in self.published
            if key in graph.mcp_scopes
            and graph.mcp_available(key, self.host.healthy_runtime)
            and actor.allows(graph.mcp_scopes[key], catalog)
        ]
        policy = self.host.composition.mcp_access
        return {
            "principal": actor.model_dump(),
            "resources": visible,
            "issuer": f"toolframe:{self.host.composition.application.id}:{policy.auth_provider}",
        }

    async def call(self, runtime, params):
        epoch, key = params.get("epoch"), params.get("key")
        self.check_epoch(runtime, epoch)
        owned = self.published.get(key)
        if not owned or key not in self.host.graph.mcp_scopes:
            raise PluginError("resource_unavailable", "MCP resource is unavailable")
        graph, resource = self.host.graph, owned.resource
        data = resource.data
        if params.get("method") != data.get("method"):
            raise PluginError(
                "undeclared_method", "MCP may call only the declared method"
            )
        actor = await self.resolve(
            runtime,
            params.get("access_context"),
            scopes=graph.mcp_scopes[key],
            activity=True,
        )
        # Authentication may yield across a policy update, reload or disconnect.
        self.check_epoch(runtime, epoch)
        if (
            graph is not self.host.graph
            or not graph.mcp_available(key, self.host.healthy_runtime)
            or self.host.runtimes[owned.owner].generation != owned.generation
        ):
            raise PluginError("resource_unavailable", "MCP resource is unavailable")
        payload = params.get("params", {})
        if resource.kind == "mcp.resource" and payload != {}:
            raise PluginError("invalid_input", "Reading a resource takes no arguments")
        if resource.kind == "mcp.resource_template":
            from toolframe_sdk.mcp import bind_template

            if not isinstance(payload, dict) or payload.keys() != {"uri"}:
                raise PluginError("invalid_input", "Expected a concrete resource URI")
            payload = bind_template(data["uri_template"], payload["uri"])
            if payload is None:
                raise PluginError("invalid_input", "Invalid resource URI")
        if resource.kind == "mcp.prompt":
            from toolframe_sdk.mcp import McpPromptData

            prompt = McpPromptData.model_validate(data)
            if prompt.messages:
                return prompt.render(payload)
            prompt.bind(payload)
        if resource.kind == "mcp.resource" and data.get("path"):
            return graph.candidates[owned.owner]["mcp_assets"][resource.id]
        root = self.host.begin_root(owned.owner, principal=actor)
        root.read_only = resource.kind != "mcp.tool"

        async def admitted():
            try:
                return await self.host.invoke(
                    root,
                    graph.mcp_targets[key],
                    data["service"],
                    data["method"],
                    payload,
                )
            finally:
                await self.host.end_root(root)

        # A disconnect must not cancel an already admitted business operation.
        task = asyncio.create_task(admitted())
        task.add_done_callback(
            lambda task: task.exception() if not task.cancelled() else None
        )
        return await asyncio.shield(task)

    async def manage(self, identity, action, params):
        if action == "policy":
            await self.host.access.admit(
                identity, ["system.settings.manage"], effective=False, activity=True
            )
            if not isinstance(params.get("mode"), str) or params["mode"] not in {
                "public",
                "protected",
            }:
                raise PluginError(
                    "invalid_request", "Supply public or protected MCP mode"
                )
            async with self.host.mutation:
                await self.host.access.admit(
                    identity, ["system.settings.manage"], effective=False
                )

                def edit(document):
                    document.setdefault("mcp_access", {})["mode"] = params["mode"]

                self.host.composition, self.host.revision = self.host.config.edit(
                    params.get("expected_revision"), edit
                )
                (await self.host.write_lock())
            return self.status()
        actor = await self.host.access.admit(
            identity,
            ["system.auth.mcp_keys"],
            effective=False,
            activity=action in {"create", "revoke"},
        )
        if action == "catalog":
            return {
                "scopes": {
                    s: item
                    for s, item in self.host.access.catalog().items()
                    if item["category"] == "business"
                    and actor.allows([s], self.host.access.catalog())
                },
                "policy": self.host.composition.mcp_access.model_dump(),
                "status": self.status(),
                "revision": self.host.config.revision,
                "max_expires_at": actor.expires_at,
                "mcp_path": "/mcp",
            }
        if action not in {"create", "list", "revoke"}:
            raise PluginError("invalid_request", "Unknown MCP key operation")
        # Credentials bypass the configuration/operation journal entirely.
        return await self.auth(action, params, principal=actor)

"""Project the selected runtime and acknowledged MCP catalog into a management view."""

from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .redaction import SENSITIVE_KEY


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Actor(Record):
    kind: str
    allowed_scopes: list[str]


class Artifact(Record):
    id: str
    version: str
    distribution: str | None
    artifact_hash: str | None
    entrypoint: str | None
    local_path: str | None


class Plugin(Record):
    id: str
    enabled: bool
    state: str
    healthy: bool
    blocked_by: list[str]
    active: Artifact | None
    candidate: Artifact | None
    generation: str | None


class Method(Record):
    owner: str
    service: str
    version: int
    method: str
    audience: Literal["internal", "business", "system"]
    required_scopes: list[str]
    read_only: bool
    input_schema: dict
    output_schema: dict
    public_api: bool
    directly_callable: bool


class Tool(Record):
    name: str
    owner: str
    target_owner: str | None
    service: str
    method: str
    required_scopes: list[str]
    read_only: bool | None
    input_schema: dict
    output_schema: dict | None
    published: bool


class Context(Record):
    schema_version: Literal[1]
    principal: Actor
    plugins: list[Plugin]
    methods: list[Method]
    tools: list[Tool]


def _artifact(home, candidate):
    if not candidate:
        return None
    path = None
    source = candidate.get("source", {})
    if source.get("kind") == "local" and source.get("path"):
        root = Path(source["path"])
        if root.is_absolute() and root.is_relative_to(home) and ".." not in root.parts:
            path = root.relative_to(home).as_posix()
    return Artifact(
        id=candidate["id"],
        version=candidate["version"],
        distribution=candidate.get("distribution"),
        artifact_hash=candidate.get("artifact_hash"),
        entrypoint=candidate.get("entrypoint"),
        local_path=path,
    )


def _schema(value):
    """Omit credential-bearing subschemas, including inline examples and defaults."""
    if isinstance(value, list):
        return [_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    if (
        value.get("writeOnly")
        or value.get("x-secret")
        or value.get("format") == "password"
    ):
        return {"writeOnly": True}
    return {
        key: _schema(item)
        for key, item in value.items()
        if not SENSITIVE_KEY.search(key)
    }


def _tool_name(owner, identifier):
    name = f"{owner}__{identifier}"
    if len(name) > 128:
        return f"{name[:115]}_{sha256(name.encode()).hexdigest()[:12]}"
    return name


def _plugins(host, rows, candidates):
    result = {}
    for name in sorted(rows.keys() | host.composition.plugins.keys()):
        row = rows.get(name, {})
        request = host.composition.plugins.get(name)
        runtime = host.runtimes.get(name)
        active = runtime and runtime.admitted and name not in host.gated
        blocked = host.graph.missing.get(name, [])
        state = row.get("runtime", {}).get("state", "installed")
        if active:
            state = "active"
        elif request is None:
            state = "removed"
        elif row.get("stopped"):
            state = "stopped"
        elif not request.enabled:
            state = "disabled"
        elif blocked:
            state = "blocked"
        elif name in host.gated:
            state = "gated"
        result[name] = Plugin(
            id=name,
            enabled=bool(request and request.enabled),
            state=state,
            healthy=host.healthy_runtime(name),
            blocked_by=blocked,
            active=_artifact(host.home, runtime.candidate) if active else None,
            candidate=_artifact(host.home, candidates.get(name)),
            generation=runtime.generation if active else None,
        )
    return result


def _tools(host, plugins, catalog):
    graph = host.graph
    mcp_scopes = getattr(graph, "mcp_scopes", {})
    publication = host.publication.get("mcp", {})
    published = set()
    if (
        publication.get("state") == "available"
        and publication.get("epoch") == catalog.get("epoch") == host.epoch
        and host.healthy_runtime(graph.providers.get("mcp"))
    ):
        published = {
            (item["owner"], item["generation"], item["resource"]["id"])
            for item in catalog.get("resources", [])
            if item["resource"]["kind"] == "mcp.tool"
        }
    for owner, definition in sorted(graph.definitions.items()):
        for resource in definition.resources:
            if resource.kind != "mcp.tool":
                continue
            data = resource.data
            service, method = data["service"], data["method"]
            target = (
                owner
                if service in definition.services
                else next(
                    (
                        supplier
                        for supplier, bound in graph.bindings[owner].values()
                        if bound == service
                    ),
                    None,
                )
            )
            spec = (
                graph.definitions[target].services[service].methods[method]
                if target
                else None
            )
            scopes = mcp_scopes.get(f"{owner}/{resource.kind}/{resource.id}")
            if scopes is None:
                # Older graphs expose only the tool and method declarations.
                scopes = resource.required_scopes + (
                    spec.required_scopes if spec else ()
                )
            output = data.get("output_schema")
            yield Tool(
                name=_tool_name(owner, resource.id),
                owner=owner,
                target_owner=target,
                service=service,
                method=method,
                required_scopes=sorted(set(scopes)),
                read_only=spec.read_only if spec else None,
                input_schema=_schema(data.get("input_schema", {"type": "object"})),
                output_schema=_schema(output)
                if isinstance(output, dict) and output.get("type") == "object"
                else None,
                published=bool(
                    target
                    and plugins[target].active
                    and (owner, plugins[owner].generation, resource.id) in published
                ),
            )


async def snapshot(host, actor, *, plugin=None, tool=None):
    rows = {row["id"]: row for row in await host.state.plugins()}
    candidates = {
        name: await host.state.candidate(row["last_candidate"])
        for name, row in rows.items()
        if row.get("last_candidate")
    }
    catalog = await host.state.meta("catalog", {})
    # No suspension while joining the live graph, admission gates and generations.
    plugins = _plugins(host, rows, candidates)
    scopes = host.access.catalog()
    tools = [
        item
        for item in _tools(host, plugins, catalog)
        if (plugin is None or item.owner == plugin)
        and (tool is None or item.name == tool)
    ]
    targets = {(item.target_owner, item.service, item.method) for item in tools}
    owners = {item.owner for item in tools} | {item.target_owner for item in tools}
    methods = []
    for owner, definition in sorted(host.graph.definitions.items()):
        for service, contract in sorted(definition.services.items()):
            for name, spec in sorted(contract.methods.items()):
                if (tool is not None or plugin not in (None, owner)) and (
                    owner,
                    service,
                    name,
                ) not in targets:
                    continue
                methods.append(
                    Method(
                        owner=owner,
                        service=service,
                        version=contract.version,
                        method=name,
                        audience=spec.audience,
                        required_scopes=sorted(spec.required_scopes),
                        read_only=spec.read_only,
                        public_api=spec.public_api,
                        input_schema=_schema(spec.input_schema),
                        output_schema=_schema(spec.output_schema),
                        directly_callable=bool(
                            spec.audience != "internal"
                            and all(
                                plugins[member].healthy
                                for member in host.graph.closure(owner)
                            )
                            and actor.allows(spec.required_scopes, scopes)
                        ),
                    )
                )
    result = Context(
        schema_version=1,
        principal=Actor(
            kind=actor.kind,
            allowed_scopes=sorted(s for s in scopes if actor.allows([s], scopes)),
        ),
        plugins=[
            item
            for name, item in plugins.items()
            if name in owners or (tool is None and plugin in (None, name))
        ],
        methods=methods,
        tools=tools,
    )
    return host.redact(result.model_dump())

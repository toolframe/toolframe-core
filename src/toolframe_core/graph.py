"""Resolve explicit service identities independently of presentation attachment."""

from graphlib import CycleError, TopologicalSorter

from toolframe_sdk import OwnedResource, PluginDefinition, PluginError, digest

PRESENTATION_KINDS = {
    "dashboard": ("dashboard.page",),
    "web": ("web.app",),
    "mcp": ("mcp.tool", "mcp.resource", "mcp.resource_template", "mcp.prompt"),
    "llms": ("llms.document",),
}
PRESENTATIONS = {
    resource: provider
    for provider, kinds in PRESENTATION_KINDS.items()
    for resource in kinds
}


class Graph:
    def __init__(self, candidates, bindings):
        self.candidates = candidates
        self.binding_preferences = dict(bindings)
        self.definitions = {
            name: PluginDefinition.model_validate(value["definition"])
            for name, value in candidates.items()
        }
        self.dependencies = {name: set() for name in candidates}
        self.bindings = {}
        self.missing = {}
        self.providers = {}
        self.sql_providers = set()
        self.stores = {}
        for name, definition in self.definitions.items():
            if definition.provider_kind == "sql":
                self.sql_providers.add(name)
            elif definition.provider_kind:
                if definition.provider_kind in self.providers:
                    raise PluginError(
                        "provider_conflict",
                        f"Only one enabled {definition.provider_kind} provider can own its routes/store",
                    )
                self.providers[definition.provider_kind] = name
        for name, definition in self.definitions.items():
            resolved = self.bindings[name] = {}
            missing = self.missing[name] = []
            for alias, requirement in definition.requires.items():
                matches = [
                    owner
                    for owner, target in self.definitions.items()
                    if requirement.service in target.services
                    and target.services[requirement.service].version
                    == requirement.version
                ]
                explicit = bindings.get(
                    f"{name}/{alias}", bindings.get(requirement.service)
                )
                if explicit:
                    matches = [owner for owner in matches if owner == explicit]
                if len(matches) > 1:
                    raise PluginError(
                        "service_ambiguous",
                        f"Bind {name}/{alias} explicitly; several plugins provide {requirement.service}",
                    )
                if not matches:
                    if not requirement.optional:
                        missing.append(requirement.service)
                    continue
                resolved[alias] = (matches[0], requirement.service)
                if not requirement.optional:
                    self.dependencies[name].add(matches[0])
            sql_requirements = {
                alias: requirement
                for alias, requirement in definition.requires.items()
                if requirement.service == "toolframe.sql"
            }
            if definition.store and not any(
                not requirement.optional for requirement in sql_requirements.values()
            ):
                raise PluginError(
                    "invalid_store_dependency",
                    "A managed store requires a non-optional SQL storage dependency",
                    {"owner": name},
                )
            storage = {
                resolved[alias][0] for alias in sql_requirements if alias in resolved
            }
            if len(storage) > 1:
                raise PluginError(
                    "multiple_store_providers",
                    "Each plugin may bind its SQL store to only one provider",
                    {"owner": name, "providers": sorted(storage)},
                )
            if storage:
                provider = next(iter(storage))
                if provider not in self.sql_providers:
                    raise PluginError(
                        "invalid_sql_provider",
                        "The SQL service must be supplied by a storage provider",
                        {"owner": name, "provider": provider},
                    )
                self.stores[name] = provider
        self.mcp_targets = {}
        self.mcp_scopes = {}
        self.mcp_pairs = {}
        self._bind_mcp()
        try:
            self.order = tuple(TopologicalSorter(self.dependencies).static_order())
        except CycleError as error:
            raise PluginError(
                "dependency_cycle", "Required service dependencies contain a cycle"
            ) from error

    def _bind_mcp(self):
        uris, tools, prompts = {}, {}, set()
        templates = []
        for owned in self.resources():
            resource = owned.resource
            if resource.kind not in PRESENTATION_KINDS["mcp"]:
                continue
            data, owner = resource.data, owned.owner
            if resource.kind == "mcp.resource":
                if data["uri"] in uris:
                    raise PluginError("duplicate_uri", "Duplicate MCP resource URI")
                uris[data["uri"]] = owned.key
                if data.get("path") and resource.id not in self.candidates[owner].get(
                    "mcp_assets", {}
                ):
                    raise PluginError("missing_asset", "Missing packaged MCP resource")
            elif resource.kind == "mcp.resource_template":
                templates.append(data["uri_template"])
            elif resource.kind == "mcp.prompt":
                if data["name"] in prompts:
                    raise PluginError("duplicate_prompt", "Duplicate MCP prompt name")
                prompts.add(data["name"])
            elif data.get("ui_uri"):
                tools[data["ui_uri"]] = owned.key
            self.mcp_scopes[owned.key] = resource.required_scopes
            service = data.get("service")
            if not service:
                continue
            definition = self.definitions[owner]
            target = owner
            if service not in definition.services:
                aliases = [
                    alias
                    for alias, req in definition.requires.items()
                    if req.service == service
                ]
                if not aliases:
                    raise PluginError(
                        "resource_target_invalid",
                        f"{owned.key} targets an undeclared service",
                    )
                targets = {
                    self.bindings[owner][a][0]
                    for a in aliases
                    if a in self.bindings[owner]
                }
                if not targets:
                    # A missing optional binding is never a static resource.
                    self.mcp_targets[owned.key] = None
                    continue
                if len(targets) != 1:
                    raise PluginError(
                        "resource_target_invalid", "Ambiguous MCP service binding"
                    )
                target = targets.pop()
            spec = (
                self.definitions[target].services[service].methods.get(data["method"])
            )
            if not spec or spec.audience != "business":
                raise PluginError(
                    "resource_target_invalid", "MCP requires a declared business method"
                )
            if resource.kind != "mcp.tool" and not spec.read_only:
                raise PluginError(
                    "resource_target_invalid",
                    "MCP resources and prompts require read-only methods",
                )
            self.mcp_targets[owned.key] = target
            self.mcp_scopes[owned.key] += spec.required_scopes
        if templates:
            from toolframe_sdk.mcp import check_template_conflicts

            try:
                check_template_conflicts(uris, templates)
            except ValueError as error:
                raise PluginError("duplicate_uri", str(error)) from None
        for uri, tool in tools.items():
            ui = uris[uri]
            self.mcp_pairs[tool] = ui
            self.mcp_pairs[ui] = tool
            self.mcp_scopes[tool] = self.mcp_scopes[ui] = tuple(
                dict.fromkeys(self.mcp_scopes[tool] + self.mcp_scopes[ui])
            )

    def mcp_available(self, key, available):
        for entry in (key, self.mcp_pairs.get(key)):
            if entry is not None:
                if not available(entry.split("/", 1)[0]):
                    return False
                if entry in self.mcp_targets:
                    target = self.mcp_targets[entry]
                    if not target or not available(target):
                        return False
        return True

    def closure(self, name, *, optional=False, available=None):
        result = set()

        def visit(owner):
            if owner in result:
                return
            result.add(owner)
            for dependency in self.dependencies.get(owner, ()):
                visit(dependency)
            if optional:
                for dependency, _ in self.bindings.get(owner, {}).values():
                    if available is None or dependency in available:
                        visit(dependency)

        visit(name)
        return result

    def dependents(self, names):
        result = set(names)
        for name in self.order:
            if self.dependencies[name] & result:
                result.add(name)
        return result

    def resources(self, generations=None):
        generations = generations or {}
        return [
            OwnedResource(
                owner=name,
                generation=generations.get(name, "candidate"),
                resource=resource,
                content=self.candidates[name].get("documents", {}).get(resource.id)
                if resource.kind == "llms.document"
                else None,
            )
            for name in sorted(self.definitions)
            for resource in self.definitions[name].resources
        ]

    def descriptor_digest(self, kind):
        kinds = (kind,) if isinstance(kind, str) else kind
        return digest(
            [
                {
                    "owner": resource.owner,
                    "resource": resource.resource.model_dump(),
                    "content": self.candidates[resource.owner]
                    .get("mcp_assets", {})
                    .get(resource.resource.id)
                    if resource.resource.kind == "mcp.resource"
                    else resource.content,
                }
                for resource in self.resources()
                if resource.resource.kind in kinds
            ]
        )

    def affected(self, replacement, changed, *, live_mcp=False):
        result = self.dependents(changed) | replacement.dependents(changed)
        for kind, resource_kind in (
            ("dashboard", "dashboard.page"),
            ("web", "web.app"),
        ):
            owners = {
                resource.owner
                for resource in self.resources() + replacement.resources()
                if resource.resource.kind == resource_kind
            }
            if result & owners:
                result |= {
                    graph.providers[kind]
                    for graph in (self, replacement)
                    if kind in graph.providers
                }
        # A live provider still restarts when it or one of its dependencies changes.
        retain = live_mcp and self.providers.get("mcp") == replacement.providers.get(
            "mcp"
        )
        if not retain and self.descriptor_digest(
            PRESENTATION_KINDS["mcp"]
        ) != replacement.descriptor_digest(PRESENTATION_KINDS["mcp"]):
            result |= {
                graph.providers["mcp"]
                for graph in (self, replacement)
                if "mcp" in graph.providers
            }
        return result

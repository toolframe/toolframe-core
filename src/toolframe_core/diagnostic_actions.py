"""Attach commands on the client, where the selected application home is known."""

import re
import shlex

from .access import operation_scopes
from .redaction import redact

_CONFIG = {"invalid_config", "configuration_invalid", "config_invalid"}
_DEPENDENCY = {
    "missing_required_service",
    "optional_service_missing",
    "dependency",
    "dependency_unavailable",
    "service_ambiguous",
    "sql_unavailable",
}
_STALE = {"stale_plan", "stale_revision"}
_REPAIR = {"forward_repair", "forward_repair_required"}


def _identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", value):
        return value
    return None


def _location(code, details, plugin):
    location = {"plugin_id": plugin} if plugin else {}
    if code not in _CONFIG:
        return location
    source = details.get("source")
    if isinstance(source, str) and re.fullmatch(
        r"TOOLFRAME_PLUGIN__[A-Z0-9_]+", source
    ):
        return {**location, "environment": source}
    path = details.get("path")
    if details.get("file") == "toolframe.toml":
        location["file"] = "toolframe.toml"
    elif plugin and source == "plugin configuration" and isinstance(path, list):
        path = ["plugins", plugin, "config", *path]
    if (
        isinstance(path, list)
        and path
        and all(re.fullmatch(r"[a-zA-Z0-9_-]+", str(part)) for part in path)
    ):
        location["key"] = ".".join(map(str, path))
    return location


def explain(error, home, operation=None):
    """Preserve the error envelope. Never turn free-form messages into arguments."""
    if not isinstance(error, dict):
        return
    code = error.get("code")
    if code not in _CONFIG | _DEPENDENCY | _STALE | _REPAIR | {"migration_required"}:
        return
    operation = operation or {}
    details = error.get("details") or {}
    plugin = _identifier(error.get("plugin_id")) or _identifier(
        details.get("plugin_id")
    )
    if code == "migration_required" or code in _REPAIR:
        plugin = _identifier(details.get("owner")) or plugin
    if not plugin and code not in _CONFIG:
        plugin = _identifier(operation.get("target"))
    location = _location(code, details, plugin)
    if location:
        error["location"] = location
    if "message" in error:
        error["message"] = redact(error["message"], set())
    actions = []

    def suggest(action, purpose, *args):
        actions.append(
            {
                "argv": ["toolframe", "--home", str(home.absolute()), *args, "--json"],
                "purpose": purpose,
                "required_scopes": list(operation_scopes(action)),
                "changes_state": action not in {"status", "operation"},
            }
        )

    identifier = operation.get("id")
    if code in _CONFIG:
        step = "Correct the reported configuration and check status again."
        suggest("status", "Inspect the configuration error", "status")
    elif code in _DEPENDENCY:
        step = "Check the required service, provider and binding."
        suggest("status", "Inspect dependencies and provider states", "status")
    elif code in _REPAIR:
        step = "Check the recorded schema change and recover the original store with its recorded provider."
        suggest("status", "Inspect forward_repair before further changes", "status")
    else:
        if isinstance(identifier, str) and re.fullmatch("[0-9a-f]{32}", identifier):
            suggest(
                "operation",
                "Inspect the failed operation",
                "operation",
                "status",
                identifier,
            )
        else:
            suggest("status", "Inspect the current deployment", "status")
        step = "Review a fresh plan before applying changes."
        kind = operation.get("kind")
        if code == "migration_required" or kind in {"migrate-apply", "migrate-plan"}:
            if plugin:
                suggest(
                    "migrate-plan",
                    "Record a migration plan for review",
                    "migrate",
                    "plan",
                    plugin,
                )
        elif kind in {"reload", "enable", "disable", "remove", "stop"} and plugin:
            suggest(
                "plan",
                "Record a replacement plan for review",
                "plan",
                "--action",
                kind,
                "--id",
                plugin,
            )
        elif kind == "apply":
            suggest("plan", "Record an application plan for review", "plan")
    error.setdefault("next_step", step)
    error["actions"] = actions


def annotate_operation(operation, home):
    if isinstance(operation, dict):
        explain(operation.get("error"), home, operation)


def annotate_status(report, home):
    explain(report.get("configuration_error"), home)
    for diagnosis in report.get("diagnoses") or ():
        explain(diagnosis, home)
    for operation in report.get("operations") or ():
        annotate_operation(operation, home)


def hints(error):
    if location := error.get("location"):
        yield "Location: " + " / ".join(location.values())
    for action in error.get("actions", []):
        effect = "writes state" if action["changes_state"] else "read only"
        scopes = ", ".join(action["required_scopes"])
        yield f"{action['purpose']} ({scopes}, {effect}): {shlex.join(action['argv'])}"

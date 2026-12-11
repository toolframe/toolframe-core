"""Resolve a plugin's public configuration before assigning its candidate identity."""

import json
import math
import re
from collections.abc import Mapping

from toolframe_sdk import PluginError, validate

PREFIX = "TOOLFRAME_PLUGIN__"
_FIELD = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_TYPES = {
    "string": (str,),
    "boolean": (bool,),
    "integer": (int,),
    "number": (int, float),
    "array": (list,),
}
PRIVATE_AWS_KEYS = (
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)


def environment_name(plugin_id, key):
    return f"{PREFIX}{plugin_id.upper().replace('-', '_')}__{key.upper()}"


def private_environment(plugin_id, environ):
    names = (environment_name(plugin_id, key) for key in PRIVATE_AWS_KEYS)
    return {name: environ[name] for name in names if name in environ}


def reserved_config_key(field):
    key = field.upper() if isinstance(field, str) else ""
    if key.startswith(PREFIX):
        key = key.rsplit("__", 1)[-1]
    return key if key in PRIVATE_AWS_KEYS else None


def _reserved_fields(value):
    pending = [value]
    visited = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, (Mapping, list, tuple)) or id(node) in visited:
            continue
        visited.add(id(node))
        if isinstance(node, Mapping):
            for field, item in node.items():
                if key := reserved_config_key(field):
                    yield node, field, key
                else:
                    pending.append(item)
        else:
            pending.extend(node)


def remove_private_settings(snapshot):
    """Repair a decoded legacy snapshot while preserving public siblings."""
    fields = list(_reserved_fields(snapshot))
    for parent, field, _ in fields:
        del parent[field]
    return bool(fields)


def _require_object(config):
    if not isinstance(config, Mapping):
        raise PluginError("config_invalid", "Supply plugin settings as an object")


def check_public_config(config):
    _require_object(config)
    for _, field, key in _reserved_fields(config):
        raise PluginError(
            "config_invalid",
            f"Supply {key} in the plugin's private environment",
            {"path": [field]},
        )
    return config


def check_plugin_request(request):
    check_public_config(request)
    if "config" in request:
        _require_object(request["config"])
    return request


def _decode(raw, kind, name, plugin_id, field):
    if kind == "string":
        return raw
    try:
        value = json.loads(raw)
    except ValueError, RecursionError:
        value = None
    if (
        type(value) in _TYPES[kind]
        and (type(value) is not float or math.isfinite(value))
        and (kind != "array" or all(isinstance(item, str) for item in value))
    ):
        return value
    expected = "array of strings" if kind == "array" else kind
    raise PluginError(
        "config_invalid",
        f"{name} must contain a JSON {expected}",
        {"plugin_id": plugin_id, "path": [field], "source": name},
    )


def _private(spec):
    return (
        spec.get("writeOnly")
        or spec.get("x-secret")
        or spec.get("format") == "password"
    )


def effective_config(plugin_id, schema, configured, environ):
    effective = dict(check_public_config(configured))
    overrides = {}
    for field, spec in schema.get("properties", {}).items():
        if not isinstance(spec, dict) or spec.get("x-toolframe-env") is not True:
            continue
        kind = spec.get("type")
        items = spec.get("items")
        if (
            not _FIELD.fullmatch(field)
            or not isinstance(kind, str)
            or kind not in _TYPES
            or field.upper() in PRIVATE_AWS_KEYS
            or _private(spec)
            or _private(schema)
            or kind == "array"
            and (
                not isinstance(items, dict)
                or items.get("type") != "string"
                or _private(items)
            )
        ):
            raise PluginError(
                "config_invalid",
                f"{plugin_id}.{field} must be a public scalar or string array with a snake_case name to use x-toolframe-env",
                {"plugin_id": plugin_id, "path": [field]},
            )
        name = environment_name(plugin_id, field)
        if name in environ:
            effective[field] = _decode(environ[name], kind, name, plugin_id, field)
            overrides[field] = name
    try:
        validate(schema, effective)
    except Exception as error:  # noqa: BLE001 -- schema and reference errors must omit the input value
        path = list(getattr(error, "absolute_path", ()))
        source = overrides.get(path[0] if path else None, "plugin configuration")
        raise PluginError(
            "config_invalid",
            f"Configuration for {plugin_id} from {source} does not match the plugin schema",
            {"plugin_id": plugin_id, "path": path, "source": source},
        ) from None
    return effective

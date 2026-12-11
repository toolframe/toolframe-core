"""Resolve a plugin's public configuration before assigning its candidate identity."""

import json
import math
import re

from jsonschema import ValidationError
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
    effective = dict(configured)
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
    except ValidationError as error:
        path = list(error.absolute_path)
        source = overrides.get(path[0] if path else None, "plugin configuration")
        raise PluginError(
            "config_invalid",
            f"Configuration for {plugin_id} from {source} does not match the plugin schema",
            {"plugin_id": plugin_id, "path": path, "source": source},
        ) from None
    return effective

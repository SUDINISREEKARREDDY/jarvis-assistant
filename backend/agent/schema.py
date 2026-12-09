"""A small, strict JSON-Schema subset for tool arguments (plan §4.5). Unsupported keywords are refused at
registration, so a schema can never silently accept more than it says.

Supported: object (properties, required, additionalProperties: false — mandatory), string (enum, minLength,
maxLength, pattern), integer (minimum, maximum, enum), boolean. No coercion: "5" is not an integer and
true is not an integer.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

_OBJECT_KEYS = {"type", "properties", "required", "additionalProperties", "description"}
_TYPE_KEYS = {
    "string": {"type", "enum", "minLength", "maxLength", "pattern", "description"},
    "integer": {"type", "minimum", "maximum", "enum", "description"},
    "boolean": {"type", "description"},
}
MAX_STRING = 1000


class SchemaError(ValueError):
    """The schema itself is invalid or uses an unsupported keyword (a programming error)."""


class ArgumentError(ValueError):
    """The arguments do not match the schema. ``reason`` is safe to log (no argument values)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def check_schema(schema: Dict[str, Any]) -> None:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise SchemaError("parameters must be an object schema")
    if set(schema) - _OBJECT_KEYS:
        raise SchemaError(f"unsupported keys {sorted(set(schema) - _OBJECT_KEYS)}")
    if schema.get("additionalProperties") is not False:
        raise SchemaError("additionalProperties must be false")
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        raise SchemaError("properties must be an object")
    for name, p in props.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name):
            raise SchemaError(f"bad property name {name!r}")
        t = p.get("type") if isinstance(p, dict) else None
        if t not in _TYPE_KEYS:
            raise SchemaError(f"property {name}: unsupported type {t!r}")
        if set(p) - _TYPE_KEYS[t]:
            raise SchemaError(f"property {name}: unsupported keys {sorted(set(p) - _TYPE_KEYS[t])}")
        if t == "string" and "enum" not in p and "maxLength" not in p:
            raise SchemaError(f"property {name}: a string needs an enum or a maxLength")
        if "pattern" in p:
            re.compile(p["pattern"])
    req = schema.get("required", [])
    if not isinstance(req, list) or any(r not in props for r in req):
        raise SchemaError("required lists unknown properties")


def validate(schema: Dict[str, Any], args: Any) -> Dict[str, Any]:
    """Return a copy of ``args`` if it matches ``schema`` exactly; otherwise raise ArgumentError."""
    if not isinstance(args, dict):
        raise ArgumentError("arguments must be an object")
    props: Dict[str, Any] = schema.get("properties", {})
    extra = [k for k in args if k not in props]
    if extra:
        raise ArgumentError("unknown argument")
    missing: List[str] = [r for r in schema.get("required", []) if r not in args]
    if missing:
        raise ArgumentError(f"missing argument {missing[0]}")
    out: Dict[str, Any] = {}
    for k, v in args.items():
        p = props[k]
        t = p["type"]
        if t == "string":
            if not isinstance(v, str):
                raise ArgumentError(f"{k} must be a string")
            if "\x00" in v or len(v) > MAX_STRING:
                raise ArgumentError(f"{k} is not allowed")
            if "enum" in p and v not in p["enum"]:
                raise ArgumentError(f"{k} is not an allowed value")
            if len(v) < p.get("minLength", 0) or len(v) > p.get("maxLength", MAX_STRING):
                raise ArgumentError(f"{k} has a bad length")
            if "pattern" in p and not re.fullmatch(p["pattern"], v):
                raise ArgumentError(f"{k} has a bad format")
        elif t == "integer":
            if not isinstance(v, int) or isinstance(v, bool):
                raise ArgumentError(f"{k} must be an integer")
            if "enum" in p and v not in p["enum"]:
                raise ArgumentError(f"{k} is not an allowed value")
            if v < p.get("minimum", v) or v > p.get("maximum", v):
                raise ArgumentError(f"{k} is out of range")
        elif t == "boolean":
            if not isinstance(v, bool):
                raise ArgumentError(f"{k} must be true or false")
        out[k] = v
    return out

"""The JSON Schema subset supported by executable tools, checked once per definition."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Any

_TYPES = {
    "null": (type(None),),
    "boolean": (bool,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "object": (dict,),
    "array": (list,),
}
_BOUNDS = {
    "string": ("minLength", "maxLength"),
    "array": ("minItems", "maxItems"),
    "number": ("minimum", "maximum"),
    "integer": ("minimum", "maximum"),
}
_COMMON = {"type", "title", "description", "enum", "default", "examples"}


def check_definition(schema: object, *, root: bool = False) -> None:
    """Reject unsupported constraints at registration, never silently ignore them."""
    if not isinstance(schema, dict):
        raise TypeError("Expected a parameter schema")
    kind = schema.get("type", "object" if root or "properties" in schema else None)
    if isinstance(kind, list) and not root:
        if len(kind) != 2 or kind[1] != "null" or kind[0] in ("null", None):
            raise ValueError("Only a single nullable parameter type is supported")
        kind = kind[0]
    if (root and kind != "object") or (
        kind is not None and (not isinstance(kind, str) or kind not in _TYPES)
    ):
        raise ValueError("Unsupported parameter type")
    keys = _COMMON.union(_BOUNDS.get(kind, ()) if kind is not None else ())
    if kind == "object":
        keys.update(("properties", "required", "additionalProperties"))
    elif kind == "array":
        keys.add("items")
    if schema.keys() - keys:
        raise ValueError(
            "Unsupported schema keywords: " + ", ".join(sorted(schema.keys() - keys))
        )
    choices = schema.get("enum", [])
    if "enum" in schema and (
        not isinstance(choices, list)
        or not choices
        or any(isinstance(c, (dict, list)) for c in choices)
    ):
        raise ValueError("Expected a nonempty scalar enum")

    properties = schema.get("properties", {})
    required = schema.get("required", [])
    extra = schema.get("additionalProperties", True)
    if (
        not isinstance(properties, dict)
        or not isinstance(required, list)
        or any(not isinstance(k, str) for k in required)
        or not isinstance(extra, bool)
        or (not extra and set(required) - properties.keys())
    ):
        raise ValueError("Invalid object schema")
    for child in properties.values():
        check_definition(child)
    if "items" in schema:
        check_definition(schema["items"])
    if kind in _BOUNDS:
        lower, upper = _BOUNDS[kind]
        low, high = schema.get(lower), schema.get(upper)
        for key in (lower, upper):
            if key in schema and (
                type(schema[key]) not in (int, float)
                or (
                    kind in ("array", "string")
                    and (type(schema[key]) is not int or schema[key] < 0)
                )
            ):
                raise ValueError("Invalid schema bound")
        if low is not None and high is not None and low > high:
            raise ValueError("Reversed schema bounds")
    if "default" in schema:
        validate(schema["default"], schema)


class ArgumentError(ValueError):
    """A failed constraint, without the supplied argument value."""

    def __init__(
        self,
        field: str,
        rule: str,
        expected: Any,
        *,
        length: int | None = None,
        hint: str = "",
    ):
        self.field = field
        self.rule = rule
        self.expected = expected
        self.length = length
        self.hint = hint
        super().__init__(
            f"Invalid argument {field} ({rule})" + (f" {hint}" if hint else "")
        )


Scalar = Callable[[Any, dict[str, Any], str], Any]


def validate(
    value: Any, schema: dict[str, Any], field: str = "$", convert: Scalar | None = None
) -> Any:
    kind = schema.get("type", "object" if "properties" in schema else None)
    if isinstance(kind, list):
        kind = "null" if value is None else kind[0]
    if convert is not None and kind not in {"array", "object"}:
        value = convert(value, schema, field)
    if kind is not None and type(value) not in _TYPES.get(kind, ()):
        raise ArgumentError(field, "type", kind)
    if isinstance(value, float) and not math.isfinite(value):
        raise ArgumentError(field, "type", "number")
    if kind in _BOUNDS:
        low, high = _BOUNDS[kind]
        length = len(value) if isinstance(value, (str, list)) else None
        size = value if length is None else length
        bounds = schema.get(low), schema.get(high)
        if low in schema and size < schema[low]:
            raise ArgumentError(
                field, low, schema[low] if length is not None else bounds
            )
        if high in schema and size > schema[high]:
            raise ArgumentError(
                field,
                high,
                schema[high] if length is not None else bounds,
                length=length,
            )
    if kind == "object" and isinstance(value, dict):
        fields = schema.get("properties", {})
        extra = schema.get(
            "additionalProperties", convert is None or "properties" not in schema
        )
        if not extra and (unknown := value.keys() - fields.keys()):
            raise ArgumentError(field, "additionalProperties", sorted(unknown))
        value = {
            key: validate(
                item, fields[key], key if convert else f"{field}.{key}", convert
            )
            if key in fields
            else item
            for key, item in value.items()
            if convert is None or item is not None or key not in fields
        }
        if missing := [k for k in schema.get("required", ()) if k not in value]:
            path = field if convert else f"{field}.{missing[0]}"
            raise ArgumentError(path, "required", missing)
        if convert is None:
            for key, child in fields.items():
                if key not in value and "default" in child:
                    value[key] = validate(child["default"], child, f"{field}.{key}")
    elif kind == "array" and isinstance(value, list) and "items" in schema:
        value = [
            validate(item, schema["items"], f"{field}[{i}]", convert)
            for i, item in enumerate(value)
        ]
    if "enum" in schema and not any(
        value == choice and isinstance(value, bool) == isinstance(choice, bool)
        for choice in schema["enum"]
    ):
        raise ArgumentError(field, "enum", schema["enum"])
    return value


def normalize_arguments(
    name: str,
    properties: dict[str, Any],
    required: Sequence[str],
    args: object,
    *,
    convert: Scalar,
) -> dict[str, Any]:
    """Normalize a prepared tool's arguments using the host's scalar conventions.

    Declared objects are closed by default. Explicit null omits a declared
    property. The callback handles any domain-specific scalar constraints.
    """
    schema = {"type": "object", "properties": properties, "required": required}
    return validate(args, schema, name, convert)

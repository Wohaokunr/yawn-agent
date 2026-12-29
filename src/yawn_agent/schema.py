"""The JSON Schema subset supported by executable tools, compiled once per definition."""

from __future__ import annotations

from collections.abc import Callable

Check = Callable[[object], bool]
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


def compile_schema(schema: object, *, root: bool = False) -> Check:
    """Reject unsupported constraints at registration, never silently ignore them."""
    if not isinstance(schema, dict):
        raise TypeError("Expected a parameter schema")
    kind = schema.get("type", "object" if root or "properties" in schema else None)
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
    children = {k: compile_schema(v) for k, v in properties.items()}
    element = compile_schema(schema["items"]) if "items" in schema else None
    low = high = None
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

    def valid(value: object) -> bool:
        if kind is not None and type(value) not in _TYPES[kind]:
            return False
        if choices and not any(
            value == c and isinstance(value, bool) == isinstance(c, bool)
            for c in choices
        ):
            return False
        if isinstance(value, dict):
            return all(key in value for key in required) and all(
                children[k](v) if k in children else extra for k, v in value.items()
            )
        if isinstance(value, list) and element and not all(map(element, value)):
            return False
        if isinstance(value, (str, list, int, float)):
            size = len(value) if isinstance(value, (str, list)) else value
            return (low is None or size >= low) and (high is None or size <= high)
        return True

    return valid

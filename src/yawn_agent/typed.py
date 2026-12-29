"""Derive the JSON contract and its Python binding together at registration."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import MISSING, fields, is_dataclass
from enum import Enum
from inspect import signature
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin, get_type_hints


def encode(value: Any) -> Any:
    """JSON default for the same Python types accepted by function tools."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in fields(value) if f.init}
    raise TypeError("Unsupported tool output")


def default(value: Any) -> object:
    if isinstance(value, (dict, list)):
        raise TypeError("Mutable parameter default")
    return json.loads(json.dumps(value, default=encode, allow_nan=False))


def identity(value: Any) -> Any:
    return value


def binding(
    annotation: Any, parents: tuple[type, ...] = ()
) -> tuple[dict[str, Any], Callable[[Any], Any]]:
    """The decoder is called only after validation and authorization."""
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        if len(args) != 2 or not isinstance(args[1], str):
            raise TypeError("Expected an argument description")
        child, decode = binding(args[0], parents)
        return {**child, "description": args[1]}, decode
    if origin in (Union, UnionType):
        if len(args) != 2 or type(None) not in args:
            raise TypeError("Only nullable unions are supported")
        child, decode = binding(next(a for a in args if a is not type(None)), parents)
        child["type"] = [child["type"], "null"]
        if "enum" in child:
            child["enum"].append(None)
        return child, lambda value: None if value is None else decode(value)
    if origin is list and args:
        child, decode = binding(args[0], parents)
        return {"type": "array", "items": child}, lambda seq: [decode(v) for v in seq]
    kinds = {str: "string", int: "integer", float: "number", bool: "boolean"}
    if annotation in kinds:
        return {"type": kinds[annotation]}, identity
    if origin is Literal or (
        isinstance(annotation, type) and issubclass(annotation, Enum)
    ):
        values = (
            list(args) if origin is Literal else [member.value for member in annotation]
        )
        if (
            not values
            or type(values[0]) not in kinds
            or any(type(v) is not type(values[0]) for v in values)
        ):
            raise TypeError("Expected a homogeneous scalar enum")
        return {
            "type": kinds[type(values[0])],
            "enum": values,
        }, identity if origin is Literal else annotation
    if isinstance(annotation, type) and is_dataclass(annotation):
        if annotation in parents:
            raise TypeError("Recursive dataclasses are unsupported")
        hints = get_type_hints(annotation, include_extras=True)
        props = {}
        required = []
        decoders = {}
        for item in fields(annotation):
            if not item.init:
                continue
            child, unpack = binding(hints[item.name], (*parents, annotation))
            props[item.name] = child
            decoders[item.name] = unpack
            if item.default is not MISSING:
                child["default"] = default(item.default)
            elif item.default_factory is list:
                child["default"] = []
            else:
                # User factories have no safe static value to approve. Require an
                # explicit value instead of running a factory in preflight.
                required.append(item.name)
        if set(signature(annotation).parameters) != props.keys():
            raise TypeError("Dataclass constructor does not match fields")

        def construct(data: dict[str, Any]) -> Any:
            value = annotation(**{k: decoders[k](v) for k, v in data.items()})
            # A custom constructor may rewrite a reviewed target, even in a
            # nested list. Compare the complete outer record only once.
            if not parents and json.dumps(
                value, default=encode, allow_nan=False, sort_keys=True
            ) != json.dumps(data, sort_keys=True):
                raise ValueError("Dataclass changed validated fields")
            return value

        return {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        }, construct
    raise TypeError("Use an explicit ToolSpec for unsupported annotations")

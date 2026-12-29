"""Derive the JSON contract and its Python binding together at registration."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import MISSING, fields, is_dataclass
from enum import Enum
from inspect import signature
from math import copysign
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


def _same_scalar(value: Any, raw: Any) -> bool:
    # Python equality alone accepts True == 1 == 1.0 and -0.0 == 0.0.
    return value is raw or (
        type(value) is type(raw)
        and value == raw
        and (type(raw) is not float or copysign(1, value) == copysign(1, raw))
    )


def binding(annotation: Any) -> tuple[dict[str, Any], Callable[[Any], Any]]:
    """The decoder is called only after validation and authorization."""
    schema, decode, matches = _binding(annotation, ())

    def checked(data: Any) -> Any:
        value = decode(data)
        # Outer constructors can also rewrite nested fields. Check the finished
        # object once, against the original, already validated JSON values.
        if not matches(value, data):
            raise ValueError("Dataclass changed validated fields")
        return value

    return schema, checked


def _binding(
    annotation: Any, parents: tuple[type, ...]
) -> tuple[dict[str, Any], Callable[[Any], Any], Callable[[Any, Any], bool]]:
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        if len(args) != 2 or not isinstance(args[1], str):
            raise TypeError("Expected an argument description")
        child, decode, matches = _binding(args[0], parents)
        return {**child, "description": args[1]}, decode, matches
    if origin in (Union, UnionType):
        if len(args) != 2 or type(None) not in args:
            raise TypeError("Only nullable unions are supported")
        child, decode, matches = _binding(
            next(a for a in args if a is not type(None)), parents
        )
        child["type"] = [child["type"], "null"]
        if "enum" in child:
            child["enum"].append(None)
        return (
            child,
            lambda value: None if value is None else decode(value),
            lambda value, raw: value is None if raw is None else matches(value, raw),
        )
    if origin is list and args:
        child, decode, matches = _binding(args[0], parents)
        return (
            {"type": "array", "items": child},
            lambda seq: [decode(v) for v in seq],
            lambda seq, raw: (
                type(seq) is list
                and len(seq) == len(raw)
                and all(matches(v, r) for v, r in zip(seq, raw))
            ),
        )
    kinds = {str: "string", int: "integer", float: "number", bool: "boolean"}
    if annotation in kinds:
        return {"type": kinds[annotation]}, identity, _same_scalar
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
        schema = {"type": kinds[type(values[0])], "enum": values}
        if origin is Literal:
            return schema, identity, _same_scalar
        return (
            schema,
            annotation,
            lambda v, raw: type(v) is annotation and _same_scalar(v.value, raw),
        )
    if isinstance(annotation, type) and is_dataclass(annotation):
        if annotation in parents:
            raise TypeError("Recursive dataclasses are unsupported")
        hints = get_type_hints(annotation, include_extras=True)
        props = {}
        required = []
        members = {}
        for item in fields(annotation):
            if not item.init:
                continue
            child, unpack, check = _binding(hints[item.name], (*parents, annotation))
            props[item.name] = child
            members[item.name] = unpack, check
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
            return annotation(
                **{k: unpack(data[k]) for k, (unpack, _) in members.items()}
            )

        def unchanged(value: Any, data: dict[str, Any]) -> bool:
            return type(value) is annotation and all(
                check(getattr(value, key, MISSING), data[key])
                for key, (_, check) in members.items()
            )

        return (
            {
                "type": "object",
                "properties": props,
                "required": required,
                "additionalProperties": False,
            },
            construct,
            unchanged,
        )
    raise TypeError("Use an explicit ToolSpec for unsupported annotations")

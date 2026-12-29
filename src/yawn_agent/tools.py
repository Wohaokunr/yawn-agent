"""Per-run validation, distinct from a host's own authorization policy."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .model import ToolCall, ToolSpec


@dataclass(frozen=True, slots=True)
class Tool:
    spec: ToolSpec
    execute: Callable[[dict[str, object]], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class ToolLimits:
    calls: int = 16
    arguments: int = 65536


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("Duplicate JSON field")
        fields[name] = value
    return fields


def _invalid(value: str) -> None:
    raise ValueError("Nonfinite number")


def parse_arguments(raw: str) -> dict[str, object]:
    """Reject ambiguous inputs and preserve parse detail for callers that can repair a request."""
    value = json.loads(
        raw, object_pairs_hook=unique_json_fields, parse_constant=_invalid
    )
    if not isinstance(value, dict):
        raise ValueError("Tool arguments must be an object")
    return value


def decode_arguments(raw: str) -> dict[str, object] | None:
    try:
        return parse_arguments(raw)
    except (ValueError, RecursionError, TypeError):
        return None


def accept_calls(
    calls: tuple[ToolCall, ...], seen: set[str], limits: ToolLimits
) -> bool:
    """Never execute part of a batch with a malformed or reused correlation id."""
    if len(calls) > limits.calls:
        return False
    ids: set[str] = set()
    for call in calls:
        if (
            not isinstance(call.id, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", call.id)
            or call.id in seen
            or call.id in ids
            or not isinstance(call.name, str)
            or not call.name.strip()
            or not isinstance(call.arguments, str)
            or len(call.arguments) > limits.arguments
        ):
            return False
        ids.add(call.id)
    seen.update(ids)
    return True

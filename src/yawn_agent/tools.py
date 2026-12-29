"""Per-run validation, distinct from a host's own authorization policy."""

from __future__ import annotations

import json
import math
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .schema import Check, compile_schema

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .engine import AgentRound
    from .model import ToolCall, ToolSpec


@dataclass(frozen=True, slots=True)
class Tool:
    spec: ToolSpec
    execute: Callable[[dict[str, object]], Awaitable[str]]
    parallel_safe: bool = field(default=False, kw_only=True)
    accepts: Check = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "accepts", compile_schema(self.spec.parameters, root=True)
        )


@dataclass(frozen=True, slots=True)
class ToolLimits:
    calls: int = 16
    arguments: int = 65536

    def __post_init__(self) -> None:
        if any(type(n) is not int or n < 0 for n in (self.calls, self.arguments)):
            raise ValueError("Tool limits must be nonnegative integers")


class InvalidToolCall(ValueError):
    """The batch was rejected before invoking any handler."""

    def __init__(self, index: int):
        super().__init__(f"Invalid tool call at index {index}")
        self.index = index


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("Duplicate JSON field")
        fields[name] = value
    return fields


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite number")
    return number


def parse_arguments(raw: str) -> dict[str, object]:
    """Reject ambiguous inputs and preserve parse detail for callers that can repair a request."""
    value = json.loads(
        raw,
        object_pairs_hook=unique_json_fields,
        parse_constant=_finite,
        parse_float=_finite,
    )
    if not isinstance(value, dict):
        raise TypeError("Tool arguments must be an object")
    return value


def decode_arguments(raw: str) -> dict[str, object] | None:
    try:
        return parse_arguments(raw)
    except (ValueError, RecursionError, TypeError):
        return None


def parse_batch(calls: tuple[ToolCall, ...]) -> tuple[dict[str, object], ...]:
    """Parse a complete batch or report the first bad index without logging input."""
    arguments = []
    for index, call in enumerate(calls):
        values = decode_arguments(call.arguments)
        if values is None:
            raise InvalidToolCall(index)
        arguments.append(values)
    return tuple(arguments)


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


@dataclass(frozen=True, slots=True)
class Invocation:
    """One validated call, with its position in the current run and batch."""

    call: ToolCall
    arguments: dict[str, object] = field(repr=False)
    step: AgentRound
    index: int
    number: int
    preamble: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class ToolOutput:
    content: str = field(repr=False)
    stop: bool = False
    cacheable: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise TypeError("Tool output must be text")


def call_key(name: str, arguments: dict[str, object]) -> str:
    """Canonical key for a host-selected, repeatable operation."""
    return (
        name
        + ":"
        + json.dumps(arguments, sort_keys=True, ensure_ascii=False, allow_nan=False)
    )


@dataclass(frozen=True, slots=True)
class ReadCache:
    """A missing key invalidates earlier reads. Only successful reads are reusable."""

    key: Callable[[str, dict[str, object]], str | None]
    duplicate: Callable[[int], str]


class WriteInProgress(RuntimeError):
    """The same operation is already in progress within this ledger."""


@dataclass(slots=True)
class WriteLedger:
    """Claim a canonical key before awaiting a side effect. Keep only settled outcomes."""

    _running: set[str] = field(default_factory=set, init=False, repr=False)
    _outcomes: dict[str, dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )

    def claim(self, key: str) -> dict[str, Any] | None:
        if key in self._running:
            raise WriteInProgress
        if key in self._outcomes:
            return deepcopy(self._outcomes[key])
        self._running.add(key)
        return None

    def record(self, key: str, outcome: dict[str, Any]) -> None:
        if key not in self._running:
            raise ValueError("Unclaimed write")
        self._outcomes[key] = deepcopy(outcome)

    def release(self, key: str) -> None:
        self._running.discard(key)

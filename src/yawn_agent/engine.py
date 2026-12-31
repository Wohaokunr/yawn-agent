"""Shared contracts and immutable round and result values."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Generic, TypeVar

from .model import ModelError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .checkpoint import Pending, WriteReceipt
    from .model import ToolCall
    from .tools import CallCheck


T = TypeVar("T")
N = TypeVar("N", int, float)


def minimum(first: N | None, second: N | None) -> N | None:
    if first is None:
        return second
    return first if second is None or first <= second else second


class Revoked(Exception):
    """Interrupt a live request before publishing more output."""


class StopRun(Exception):
    """An operation cannot continue. Only the safe reason reaches the caller."""

    def __init__(self, reason: str):
        self.reason = reason


@dataclass(frozen=True, slots=True)
class AgentRound:
    index: int
    final: bool
    stopped_early: bool
    remaining_tokens: int | None = None
    remaining_calls: int | None = None
    on_text: Callable[[str], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )
    current: Callable[[], Awaitable[bool]] | None = field(
        default=None, repr=False, compare=False
    )
    max_output_tokens: int | None = None
    settled_tools: frozenset[str] = frozenset()
    forget_reads: Callable[[set[str]], None] | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True, kw_only=True, init=False)
class Totals:
    """The same cumulative measurements survive a stop and a handoff."""

    # On Python 3.10 the concrete dataclasses allocate all inherited slots.
    __slots__ = ()

    rounds: int = 0
    tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reported_tokens: int = 0
    repairs: int = 0
    calls: int = 0
    attempts: int | None = None
    proposals: int = 0
    dispatched: int = 0
    reused: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentResult(Totals, Generic[T]):
    text: str = field(default="", repr=False, kw_only=False)
    reason: str = "stop"
    phase: str = ""
    committed: bool = False
    planned: tuple[ToolCall, ...] = field(default=(), repr=False)
    checks: tuple[CallCheck, ...] = field(default=(), repr=False)
    waiting: tuple[Pending, ...] = field(default=(), repr=False)

    run_id: str = ""
    task_id: str = ""
    issue: tuple[str, str] | None = None
    elapsed: float = 0.0
    writes: tuple[WriteReceipt, ...] = field(default=(), repr=False)

    value: T | None = field(default=None, repr=False)

    @property
    def completed(self) -> bool:
        """The model produced an accepted final output, independent of delivery."""
        return self.reason == "stop"

    @property
    def exhausted(self) -> bool:
        return self.reason == "budget"

    def require(self) -> T:
        """Return the validated output, or raise without exposing provider text."""
        if not self.completed or self.value is None:
            raise ModelError(self.reason if self.reason != "stop" else "missing_output")
        return self.value

    def cost(self, input_rate: float, output_rate: float) -> float | None:
        """Prices per reported token. No guess when either counter is missing."""
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens * input_rate + self.output_tokens * output_rate

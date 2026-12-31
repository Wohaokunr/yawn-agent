"""Shared limits and immutable round and result values."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from .tools import ToolLimits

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


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentResult(Generic[T]):
    text: str = field(default="", repr=False, kw_only=False)
    reason: str = "stop"
    phase: str = ""
    committed: bool = False
    rounds: int = 0
    tokens: int | None = None
    planned: tuple[ToolCall, ...] = field(default=(), repr=False)
    checks: tuple[CallCheck, ...] = field(default=(), repr=False)
    waiting: tuple[Pending, ...] = field(default=(), repr=False)
    input_tokens: int | None = None
    output_tokens: int | None = None

    run_id: str = ""
    task_id: str = ""
    reported_tokens: int = 0
    repairs: int = 0
    issue: tuple[str, str] | None = None
    calls: int = 0
    elapsed: float = 0.0
    writes: tuple[WriteReceipt, ...] = field(default=(), repr=False)

    attempts: int | None = None
    proposals: int = 0
    dispatched: int = 0
    reused: int = 0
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
            from .model import ModelError

            raise ModelError(self.reason if self.reason != "stop" else "missing_output")
        return self.value

    def cost(self, input_rate: float, output_rate: float) -> float | None:
        """Prices per reported token. No guess when either counter is missing."""
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens * input_rate + self.output_tokens * output_rate


@dataclass(frozen=True, slots=True)
class Budget:
    rounds: int = 8
    seconds: float | None = None
    tokens: int | None = None
    batch: ToolLimits = field(default_factory=ToolLimits)
    tool_calls: int | None = None
    max_output_tokens: int | None = None
    model_seconds: float | None = None

    @classmethod
    def _load(cls, data: dict[str, Any]) -> Budget:
        return cls(**{**data, "batch": ToolLimits(**data["batch"])})

    def tightened(self, original: Budget) -> Budget:
        """Intersect live limits with the original grant across every dimension."""
        return Budget(
            rounds=min(self.rounds, original.rounds),
            tool_calls=minimum(self.tool_calls, original.tool_calls),
            seconds=minimum(self.seconds, original.seconds),
            tokens=minimum(self.tokens, original.tokens),
            max_output_tokens=minimum(
                self.max_output_tokens, original.max_output_tokens
            ),
            model_seconds=minimum(self.model_seconds, original.model_seconds),
            batch=ToolLimits(
                min(self.batch.calls, original.batch.calls),
                min(self.batch.arguments, original.batch.arguments),
                min(self.batch.parallel, original.batch.parallel),
            ),
        )

    def remaining(
        self,
        *,
        rounds: int,
        tool_calls: int,
        seconds: float,
        tokens: int | None = 0,
        original: Budget | None = None,
    ) -> tuple[Budget, Budget | None]:
        """Tighten a host-owned task limit and subtract its cumulative active usage."""

        if (
            any(type(n) is not int or n < 0 for n in (rounds, tool_calls))
            or not math.isfinite(seconds)
            or seconds < 0
            or (tokens is not None and (type(tokens) is not int or tokens < 0))
        ):
            raise ValueError("Invalid cumulative usage")
        cap = self.tightened(original) if original else self
        if cap.seconds is not None and seconds >= cap.seconds:
            raise asyncio.TimeoutError
        if rounds >= cap.rounds or (
            cap.tokens is not None and (tokens is None or tokens >= cap.tokens)
        ):
            return cap, None
        return cap, replace(
            cap,
            rounds=cap.rounds - rounds,
            tool_calls=max(0, cap.tool_calls - tool_calls)
            if cap.tool_calls is not None
            else None,
            seconds=cap.seconds - seconds if cap.seconds is not None else None,
            tokens=cap.tokens - tokens
            if cap.tokens is not None and tokens is not None
            else None,
        )

    def __post_init__(self) -> None:
        if type(self.rounds) is not int or self.rounds < 1:
            raise ValueError("rounds must be a positive integer")
        if self.tokens is not None and (
            type(self.tokens) is not int or self.tokens < 1
        ):
            raise ValueError("tokens must be a positive integer")
        if self.tool_calls is not None and (
            type(self.tool_calls) is not int or self.tool_calls < 0
        ):
            raise ValueError("tool_calls must be a nonnegative integer")
        if self.max_output_tokens is not None and (
            type(self.max_output_tokens) is not int or self.max_output_tokens < 1
        ):
            raise ValueError("max_output_tokens must be a positive integer")
        for limit in (self.seconds, self.model_seconds):
            if limit is not None and (
                type(limit) not in (int, float)
                or not math.isfinite(limit)
                or limit <= 0
            ):
                raise ValueError("Time limits must be finite and positive")

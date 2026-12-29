"""Shared limits and immutable round and result values."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .tools import ToolLimits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .checkpoint import Pending, WriteReceipt
    from .model import ToolCall
    from .tools import CallCheck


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


@dataclass(frozen=True, slots=True)
class AgentResult:
    text: str = field(default="", repr=False)
    exhausted: bool = False
    reason: str = "stop"
    rounds: int = 0
    tokens: int | None = None
    planned: tuple[ToolCall, ...] = field(default=(), repr=False)
    checks: tuple[CallCheck, ...] = field(default=(), repr=False)
    waiting: tuple[Pending, ...] = field(default=(), repr=False)
    input_tokens: int | None = None
    output_tokens: int | None = None

    task_id: str = ""
    calls: int = 0
    elapsed: float = 0.0
    writes: tuple[WriteReceipt, ...] = field(default=(), repr=False)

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

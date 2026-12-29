"""Shared limits and immutable round and result values."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .tools import ToolLimits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .model import ToolCall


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


@dataclass(frozen=True, slots=True)
class AgentResult:
    text: str = field(default="", repr=False)
    exhausted: bool = False
    reason: str = "stop"
    rounds: int = 0
    tokens: int | None = None
    planned: tuple[ToolCall, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class Budget:
    rounds: int = 8
    seconds: float | None = None
    tokens: int | None = None
    batch: ToolLimits = field(default_factory=ToolLimits)
    tool_calls: int | None = None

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
        if self.seconds is not None and (
            type(self.seconds) not in (int, float)
            or not math.isfinite(self.seconds)
            or self.seconds <= 0
        ):
            raise ValueError("seconds must be finite and positive")

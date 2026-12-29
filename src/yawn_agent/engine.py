"""Bounded model and tool loop shared by standalone runs and host integrations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .tools import InvalidToolCall, ToolLimits, accept_calls

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .model import Reply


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


@dataclass(frozen=True, slots=True)
class AgentResult:
    text: str = field(default="", repr=False)
    exhausted: bool = False
    reason: str = "stop"
    rounds: int = 0
    tokens: int | None = None


@dataclass(slots=True)
class AgentEngine:
    """One loop per request. Hosts may extend the round limit during discovery."""

    round_limit: int
    complete: Callable[[AgentRound], Awaitable[Reply | None]]
    execute: Callable[[Reply, AgentRound], Awaitable[bool]]
    stop_tools: Callable[[], bool] | None = None
    regenerate: Callable[[str], bool] | None = None
    limits: ToolLimits = field(default_factory=ToolLimits)
    token_limit: int | None = None
    call_limit: int | None = None

    async def run(self) -> AgentResult:
        index = 0
        tokens: int | None = 0
        remaining = self.token_limit
        seen: set[str] = set()

        def end(reason: str, text: str = "") -> AgentResult:
            return AgentResult(text, reason == "budget", reason, index, tokens)

        while index < self.round_limit:
            stopped = index > 0 and self.stop_tools is not None and self.stop_tools()
            step = AgentRound(
                index,
                stopped or index + 1 == self.round_limit,
                stopped,
                remaining,
                self.call_limit - len(seen) if self.call_limit is not None else None,
            )
            message = await self.complete(step)
            index += 1
            if message is None:
                tokens = None
                return end("unavailable")
            usage = message.tokens
            if type(usage) is not int or usage < 0:
                tokens = None
            elif tokens is not None:
                tokens += usage
            if message.finish not in {"stop", "tool_calls", "function_call"}:
                return end(message.finish)
            if self.token_limit is not None:
                if tokens is None:
                    return end("usage_missing")
                remaining = self.token_limit - tokens
                if remaining < 0 or (remaining == 0 and message.tool_calls):
                    return end("budget")
            if message.tool_calls:
                if not accept_calls(message.tool_calls, seen, self.limits):
                    return end("invalid_calls")
                if self.call_limit is not None and len(seen) > self.call_limit:
                    return end("budget")
                try:
                    if await self.execute(message, step) is not True:
                        return end("stopped")
                except InvalidToolCall:
                    return end("invalid_calls")
                continue
            if message.finish != "stop":
                return end("invalid_calls")
            text = (message.content or "").strip()
            if not step.final and self.regenerate is not None and self.regenerate(text):
                if remaining == 0:
                    return end("budget")
                continue
            return end("stop" if text else "empty", text)
        return end("budget")

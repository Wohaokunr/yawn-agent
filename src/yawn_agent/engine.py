"""Bounded model and tool loop shared by standalone runs and host integrations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .tools import ToolLimits, accept_calls

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .model import Reply


@dataclass(frozen=True, slots=True)
class AgentRound:
    index: int
    final: bool
    stopped_early: bool


@dataclass(frozen=True, slots=True)
class AgentResult:
    text: str = ""
    exhausted: bool = False
    reason: str = "stop"


@dataclass(slots=True)
class AgentEngine:
    """一次请求一个实例，工具按回合串行执行。工具发现可以调整剩余轮数。"""

    round_limit: int
    complete: Callable[[AgentRound], Awaitable[Reply | None]]
    execute: Callable[[Reply, AgentRound], Awaitable[bool]]
    stop_tools: Callable[[], bool] | None = None
    regenerate: Callable[[str], bool] | None = None

    limits: ToolLimits = ToolLimits()

    async def run(self) -> AgentResult:
        index = 0
        seen: set[str] = set()
        while index < self.round_limit:
            stopped = index > 0 and self.stop_tools is not None and self.stop_tools()
            step = AgentRound(index, stopped or index + 1 == self.round_limit, stopped)
            message = await self.complete(step)
            if message is None:
                return AgentResult(reason="unavailable")
            if message.finish not in {"stop", "tool_calls", "function_call"}:
                return AgentResult(reason=message.finish)
            if not message.tool_calls and message.finish != "stop":
                return AgentResult(reason="invalid_calls")
            index += 1
            if message.tool_calls:
                if not accept_calls(message.tool_calls, seen, self.limits):
                    return AgentResult(reason="invalid_calls")
                if not await self.execute(message, step):
                    return AgentResult(reason="stopped")
                continue
            text = (message.content or "").strip()
            if not step.final and self.regenerate is not None and self.regenerate(text):
                continue
            return AgentResult(text)
        return AgentResult(exhausted=True, reason="budget")

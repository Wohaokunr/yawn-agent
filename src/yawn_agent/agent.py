"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .engine import AgentEngine, AgentResult
from .model import Message, ModelRequest, Reply
from .tools import ToolLimits, decode_arguments

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .engine import AgentRound
    from .model import Model, ToolCall
    from .tools import Tool


@dataclass(frozen=True, slots=True)
class Budget:
    rounds: int = 8
    seconds: float | None = None
    tokens: int | None = None
    batch: ToolLimits = ToolLimits()

    def __post_init__(self) -> None:
        if (
            self.rounds < 1
            or (self.seconds is not None and self.seconds <= 0)
            or (self.tokens is not None and self.tokens < 1)
        ):
            raise ValueError("Budgets must be positive")


@dataclass(frozen=True, slots=True)
class Agent:
    model: Model
    tools: tuple[Tool, ...] = ()
    budget: Budget = Budget()

    def __post_init__(self) -> None:
        if len({item.spec.name for item in self.tools}) != len(self.tools):
            raise ValueError("Duplicate tool definition")


@dataclass(slots=True)
class AgentSession:
    messages: list[Message] = field(default_factory=list, repr=False)
    _running: bool = field(init=False, default=False, repr=False)


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    step: int
    call_id: str = ""


@dataclass(slots=True)
class AgentRun:
    agent: Agent
    session: AgentSession
    permit: Callable[[ToolCall], Awaitable[bool]] | None = None
    events: list[Event] = field(default_factory=list, init=False)
    _used: bool = field(default=False, init=False)
    _remaining: int | None = field(default=None, init=False)
    _pending: list[Message] = field(default_factory=list, init=False, repr=False)

    async def _step(self, step: AgentRound) -> Reply:
        self.events.append(Event("model", step.index))
        if self._remaining is not None and self._remaining <= 0:
            return Reply(finish="budget")
        tools = () if step.final else tuple(t.spec for t in self.agent.tools)
        reply = await self.agent.model.complete(
            ModelRequest(tuple(self._pending), tools, self._remaining)
        )
        if self._remaining is not None:
            if reply.tokens is None or reply.tokens < 0:
                return Reply(finish="usage_missing")
            self._remaining -= reply.tokens
            if self._remaining < 0 or (self._remaining == 0 and reply.tool_calls):
                return Reply(finish="budget")
        if step.final and reply.tool_calls:
            return Reply(finish="budget")
        return reply

    async def _execute(self, reply: Reply, step: AgentRound) -> bool:
        registry = {tool.spec.name: tool for tool in self.agent.tools}
        prepared = []
        for call in reply.tool_calls:
            arguments = decode_arguments(call.arguments)
            if call.name not in registry or arguments is None:
                return False
            prepared.append((call, arguments))
        self._pending.append(
            Message(
                "assistant",
                reply.content,
                calls=reply.tool_calls,
                continuation=reply.continuation,
            )
        )
        for call, arguments in prepared:
            if self.permit is not None and not await self.permit(call):
                self.events.append(Event("denied", step.index, call.id))
                return False
            self.events.append(Event("tool", step.index, call.id))
            content = await registry[call.name].execute(arguments)
            if not isinstance(content, str):
                raise TypeError("Tool output must be text")
            self._pending.append(Message("tool", content, call_id=call.id))
        return True

    async def run(self, message: Message) -> AgentResult:
        if self._used or self.session._running:
            raise RuntimeError("Run consumed or session busy")
        self.session._running = self._used = True
        try:
            budget = self.agent.budget
            self._remaining = budget.tokens
            self._pending = [*self.session.messages, message]
            engine = AgentEngine(
                budget.rounds, self._step, self._execute, limits=budget.batch
            )
            result = await asyncio.wait_for(engine.run(), timeout=budget.seconds)
            if result.reason == "stop":
                self.session.messages[:] = [
                    *self._pending,
                    Message("assistant", result.text),
                ]
            return result
        finally:
            self.session._running = False
            self._pending.clear()

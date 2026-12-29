"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .engine import AgentEngine, AgentResult
from .model import Message, ModelRequest, Reply
from .tools import InvalidToolCall, ToolLimits, parse_batch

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


@dataclass(frozen=True, slots=True)
class Agent:
    model: Model
    tools: tuple[Tool, ...] = ()
    budget: Budget = field(default_factory=Budget)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", tuple(self.tools))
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
    tool: str = ""


class _Revoked(Exception):
    """Interrupt a live request before publishing more output."""


@dataclass(slots=True)
class AgentRun:
    agent: Agent
    session: AgentSession
    permit: Callable[[ToolCall], Awaitable[bool]] | None = None
    allowed_tools: frozenset[str] | None = None
    current: Callable[[], Awaitable[bool]] | None = None
    on_text: Callable[[str], Awaitable[None]] | None = None
    events: list[Event] = field(default_factory=list, init=False)
    _used: bool = field(default=False, init=False)
    _tools: dict[str, Tool] = field(init=False, repr=False)
    _pending: list[Message] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self._tools = {
            t.spec.name: t
            for t in self.agent.tools
            if self.allowed_tools is None or t.spec.name in self.allowed_tools
        }

    async def _authorize(self) -> None:
        if self.current is not None and await self.current() is not True:
            raise _Revoked

    async def _publish(self, text: str) -> None:
        await self._authorize()
        if self.on_text is not None:
            await self.on_text(text)

    async def _step(self, step: AgentRound) -> Reply:
        await self._authorize()
        self.events.append(Event("model", step.index))
        tools = (
            ()
            if step.final
            or step.remaining_calls == 0
            or self.agent.budget.batch.calls == 0
            else tuple(t.spec for t in self._tools.values())
        )
        reply = await self.agent.model.complete(
            ModelRequest(
                tuple(self._pending),
                tools,
                step.remaining_tokens,
                self._publish if self.on_text is not None else None,
            )
        )
        await self._authorize()
        if step.final and reply.tool_calls:
            return replace(reply, finish="budget", tool_calls=(), content="")
        return reply

    async def _execute(self, reply: Reply, step: AgentRound) -> bool:
        try:
            arguments = parse_batch(reply.tool_calls)
            for index, (call, values) in enumerate(
                zip(reply.tool_calls, arguments, strict=True)
            ):
                tool = self._tools.get(call.name)
                if tool is None or not tool.accepts(values):
                    raise InvalidToolCall(index)
        except InvalidToolCall as exc:
            self.events.append(
                Event("invalid", step.index, reply.tool_calls[exc.index].id)
            )
            raise
        self._pending.append(
            Message(
                "assistant",
                reply.content,
                calls=reply.tool_calls,
                continuation=reply.continuation,
            )
        )
        for call, values in zip(reply.tool_calls, arguments, strict=True):
            if self.permit is not None and await self.permit(call) is not True:
                self.events.append(Event("denied", step.index, call.id))
                return False
            await self._authorize()
            self.events.append(Event("tool", step.index, call.id, call.name))
            content = await self._tools[call.name].execute(values)
            await self._authorize()
            if not isinstance(content, str):
                raise TypeError("Tool output must be text")
            self._pending.append(Message("tool", content, call_id=call.id))
        return True

    async def run(self, message: Message | str) -> AgentResult:
        if self._used or self.session._running:
            raise RuntimeError("Run consumed or session busy")
        self.session._running = self._used = True
        try:
            budget = self.agent.budget
            if isinstance(message, str):
                message = Message("user", message)
            self._pending = [*self.session.messages, message]
            engine = AgentEngine(
                budget.rounds,
                self._step,
                self._execute,
                limits=budget.batch,
                token_limit=budget.tokens,
                call_limit=budget.tool_calls,
            )
            result = await asyncio.wait_for(engine.run(), timeout=budget.seconds)
            if result.reason == "stop":
                # Provider state (including reasoning) is private to the current run.
                self.session.messages[:] = [
                    *(
                        replace(item, continuation=None)
                        if item.continuation is not None
                        else item
                        for item in self._pending
                    ),
                    Message("assistant", result.text),
                ]
            return result
        except _Revoked:
            return AgentResult(
                reason="revoked", rounds=sum(e.kind == "model" for e in self.events)
            )
        finally:
            self.session._running = False
            self._pending.clear()

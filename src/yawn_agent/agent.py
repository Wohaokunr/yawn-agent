"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .engine import AgentResult, AgentRound, Budget
from .model import Message, ModelError, ModelRequest, Reply
from .tools import (
    InvalidToolCall,
    Invocation,
    ReadCache,
    ToolOutput,
    accept_calls,
    parse_batch,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .model import Model, ToolCall
    from .tools import Tool


@dataclass(frozen=True, slots=True)
class Agent:
    model: Model
    tools: tuple[Tool, ...] = ()
    budget: Budget = field(default_factory=Budget)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", tuple(self.tools))
        if len({item.spec.name for item in self.tools}) != len(self.tools):
            raise ValueError("Duplicate tool definition")


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPlan:
    """A prepared model context, e.g. a host-owned multimodal transcript.

    The model callback supplies one reply. The runtime owns validation, dispatch,
    authorization, budgets and correlation. Replay receives only complete batches.
    """

    complete: Callable[[AgentRound], Awaitable[Reply | None]]
    budget: Budget = field(default_factory=Budget)
    execute: Callable[[Invocation], Awaitable[ToolOutput]] | None = None
    replay: Callable[[Reply, tuple[str, ...]], None] | None = None
    preflight: Callable[[Invocation], bool | ToolOutput] | None = None
    repair: Callable[[ToolCall, str], str] | None = None
    after_batch: Callable[[], Awaitable[None]] | None = None
    final_tools: frozenset[str] = frozenset()
    control_tools: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "final_tools", frozenset(self.final_tools))
        object.__setattr__(self, "control_tools", frozenset(self.control_tools))
        if self.control_tools and self.repair is None:
            raise ValueError("Bind a repair response for calls beyond the budget")
        if (self.execute is None) != (self.replay is None):
            raise ValueError("Tool execution and replay must be bound together")
        if self.execute is not None and self.preflight is None:
            raise ValueError("Bind a preflight validator for executable tools")


@dataclass(slots=True)
class AgentSession:
    messages: list[Message] = field(default_factory=list, repr=False)
    retain_continuations: bool = field(default=False, kw_only=True)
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
    agent: Agent | RunPlan
    session: AgentSession = field(default_factory=AgentSession)
    permit: Callable[[ToolCall], Awaitable[bool]] | None = None
    allowed_tools: frozenset[str] | None = None
    current: Callable[[], Awaitable[bool]] | None = None
    on_text: Callable[[str], Awaitable[None]] | None = None
    stop_tools: Callable[[], bool] | None = None
    regenerate: Callable[[str], bool] | None = None
    reads: ReadCache | None = None
    on_event: Callable[[Event], None] | None = None
    dry_run: bool = field(default=False, kw_only=True)
    events: list[Event] = field(default_factory=list, init=False)
    _used: bool = field(default=False, init=False)
    _tools: dict[str, Tool] = field(init=False, repr=False)
    _pending: list[Message] = field(default_factory=list, init=False, repr=False)

    calls: int = field(init=False, default=0)
    _reads: dict[str, tuple[str, int]] = field(
        default_factory=dict, init=False, repr=False
    )
    _round_limit: int = field(init=False, repr=False)
    _plan: RunPlan = field(init=False, repr=False)

    def __post_init__(self) -> None:
        budget = self.agent.budget
        self._round_limit = budget.rounds
        if isinstance(self.agent, Agent):
            self._tools = {
                t.spec.name: t
                for t in self.agent.tools
                if self.allowed_tools is None or t.spec.name in self.allowed_tools
            }
            self._plan = RunPlan(
                complete=self._complete,
                execute=self._handle,
                preflight=self._accepts,
                replay=self._append,
                budget=budget,
            )
        else:
            self._plan = self.agent

    def _record(self, event: Event) -> None:
        self.events.append(event)
        if self.on_event is not None:
            with suppress(Exception):
                self.on_event(event)

    def extend_rounds(self, limit: int) -> None:
        """Extend a live run after discovery without changing the reusable definition."""
        if type(limit) is not int or limit < 1:
            raise ValueError("Invalid round limit")
        self._round_limit = max(limit, self._round_limit)

    def forget_reads(self, call_ids: set[str]) -> None:
        """Allow a fresh read when the original tool output left the context."""
        self._reads = {
            key: source
            for key, source in self._reads.items()
            if source[0] not in call_ids
        }

    async def _authorize(self) -> None:
        if self.current is not None and await self.current() is not True:
            raise _Revoked

    def _tools_closed(self) -> bool:
        return self.stop_tools is not None and self.stop_tools()

    async def _publish(self, text: str) -> None:
        await self._authorize()
        if self.on_text is not None:
            await self.on_text(text)

    async def _run(self) -> AgentResult:
        budget = self._plan.budget
        rounds = 0
        tokens: int | None = 0
        remaining = budget.tokens
        seen: set[str] = set()

        def end(reason: str, text: str = "") -> AgentResult:
            return AgentResult(text, reason == "budget", reason, rounds, tokens)

        while rounds < self._round_limit:
            await self._authorize()
            stopped = self._tools_closed()
            step = AgentRound(
                rounds,
                stopped or (not self.dry_run and rounds + 1 == self._round_limit),
                stopped,
                remaining,
                max(0, budget.tool_calls - self.calls)
                if budget.tool_calls is not None
                else None,
                self._publish
                if self.on_text is not None and not self.dry_run
                else None,
                self.current,
            )
            self._record(Event("model", rounds))
            try:
                message = await self._plan.complete(step)
            except ModelError as exc:
                if str(exc) != "revoked":
                    raise
                raise _Revoked from exc
            rounds += 1
            await self._authorize()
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
            if budget.tokens is not None:
                if tokens is None:
                    return end("usage_missing")
                remaining = budget.tokens - tokens
                if remaining < 0 or (remaining == 0 and message.tool_calls):
                    return end("budget")
            if calls := message.tool_calls:
                if step.final and (
                    step.stopped_early
                    or any(call.name not in self._plan.final_tools for call in calls)
                ):
                    return end("budget")
                if self._tools_closed():
                    if self.dry_run:
                        return end("budget")
                    continue
                if not accept_calls(calls, seen, budget.batch):
                    return end("invalid_calls")
                if (
                    step.remaining_calls is not None
                    and len(calls) > step.remaining_calls
                    and not self._plan.control_tools
                ):
                    return end("budget")
                if self.allowed_tools is not None:
                    for call in calls:
                        if call.name not in self.allowed_tools:
                            self._record(Event("denied", step.index, call.id))
                            return end("invalid_calls")
                if self.dry_run:
                    for call in calls:
                        self._record(Event("planned", step.index, call.id, call.name))
                    return AgentResult(
                        message.content, False, "planned", rounds, tokens, planned=calls
                    )
                try:
                    if not await self._execute(message, step):
                        return end("stopped")
                except InvalidToolCall:
                    return end("invalid_calls")
                continue
            if message.finish != "stop":
                return end("invalid_calls")
            text = (message.content or "").strip()
            if self.dry_run:
                return end("preview" if text else "empty", text)
            if not step.final and self.regenerate is not None and self.regenerate(text):
                if remaining == 0:
                    return end("budget")
                continue
            if text and isinstance(self.agent, Agent):
                self._pending.append(
                    Message("assistant", text, continuation=message.continuation)
                )
            return end("stop" if text else "empty", text)
        return end("budget")

    async def _complete(self, step: AgentRound) -> Reply:
        assert isinstance(self.agent, Agent)
        tools = (
            ()
            if step.final
            or step.remaining_calls == 0
            or self.agent.budget.batch.calls == 0
            else tuple(t.spec for t in self._tools.values())
        )
        return await self.agent.model.complete(
            ModelRequest(
                tuple(self._pending),
                tools,
                step.remaining_tokens,
                step.on_text,
                step.current,
            )
        )

    def _accepts(self, item: Invocation) -> bool:
        tool = self._tools.get(item.call.name)
        return tool is not None and tool.accepts(item.arguments)

    async def _handle(self, item: Invocation) -> ToolOutput:
        return ToolOutput(await self._tools[item.call.name].execute(item.arguments))

    def _append(self, reply: Reply, outputs: tuple[str, ...]) -> None:
        calls = reply.tool_calls
        self._pending.append(
            Message(
                "assistant", reply.content, calls=calls, continuation=reply.continuation
            )
        )
        self._pending.extend(
            Message("tool", text, call_id=call.id)
            for call, text in zip(calls, outputs, strict=True)
        )

    async def _replay(self, reply: Reply, outputs: list[str]) -> None:
        assert self._plan.replay is not None
        if not outputs:
            return
        if len(outputs) < len(reply.tool_calls):
            # A provider continuation may include additional, unexecuted calls.
            reply = replace(
                reply, tool_calls=reply.tool_calls[: len(outputs)], continuation=None
            )
        self._plan.replay(reply, tuple(outputs))
        if self._plan.after_batch is not None:
            await self._plan.after_batch()
            await self._authorize()

    async def _invoke(self, item: Invocation) -> ToolOutput:
        name = item.call.name
        key = self.reads.key(name, item.arguments) if self.reads else None
        if key is None:
            self._reads.clear()
        elif source := self._reads.get(key):
            assert self.reads is not None
            self._record(Event("reused", item.step.index, item.call.id, name))
            return ToolOutput(self.reads.duplicate(source[1]))
        self._record(Event("tool", item.step.index, item.call.id, name))
        assert self._plan.execute is not None
        result = await self._plan.execute(item)
        if key is not None and result.cacheable:
            self._reads[key] = (item.call.id, item.step.index + 1)
        return result

    async def _execute(self, reply: Reply, step: AgentRound) -> bool:
        plan = self._plan
        if plan.execute is None or plan.preflight is None:
            raise InvalidToolCall(0)
        try:
            arguments = parse_batch(reply.tool_calls)
        except InvalidToolCall as exc:
            self._record(Event("invalid", step.index, reply.tool_calls[exc.index].id))
            if plan.repair is None:
                raise
            self.calls += len(reply.tool_calls)
            await self._replay(
                reply,
                [
                    plan.repair(
                        call, "invalid_args" if i == exc.index else "batch_rejected"
                    )
                    for i, call in enumerate(reply.tool_calls)
                ],
            )
            return True

        batch: list[tuple[Invocation, ToolOutput | None]] = []
        for index, (call, values) in enumerate(
            zip(reply.tool_calls, arguments, strict=True)
        ):
            item = Invocation(
                call, values, step, index, self.calls + index + 1, reply.content
            )
            decision = plan.preflight(item)
            if (
                decision is True
                and step.remaining_calls is not None
                and index >= step.remaining_calls
                and call.name not in plan.control_tools
            ):
                # Plans with control tools can still report progress or finish.
                assert plan.repair is not None
                decision = ToolOutput(plan.repair(call, "budget"))
            if decision is True:
                batch.append((item, None))
            elif isinstance(decision, ToolOutput):
                batch.append((item, decision))
            else:
                self._record(Event("invalid", step.index, call.id))
                raise InvalidToolCall(index)

        # Only explicitly independent tools can overlap. Prepared plans may share
        # mutable state or stop on a side effect, so preserve their serial contract.
        if (
            len(batch) > 1
            and isinstance(self.agent, Agent)
            and self.permit is None
            and self.current is None
            and self.stop_tools is None
            and self.reads is None
            and all(self._tools[item.call.name].parallel_safe for item, _ in batch)
        ):
            tasks = [asyncio.create_task(self._invoke(item)) for item, _ in batch]
            try:
                results = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            self.calls += len(batch)
            await self._replay(reply, [result.content for result in results])
            return True

        outputs: list[str] = []
        stopped = False
        for item, rejection in batch:
            if item.index and self._tools_closed():
                break
            call = item.call
            if rejection is not None:
                self._record(Event("denied", step.index, call.id))
                result = rejection
            else:
                if self.permit is not None and await self.permit(call) is not True:
                    self._record(Event("denied", step.index, call.id))
                    await self._authorize()
                    stopped = True
                    break
                await self._authorize()
                if self._tools_closed():
                    break
                result = await self._invoke(item)
            self.calls = item.number
            if rejection is None:
                await self._authorize()
            outputs.append(result.content)
            if result.stop:
                stopped = True
                break
        await self._replay(reply, outputs)
        return not stopped

    async def run(self, message: Message | str | None = None) -> AgentResult:
        if self._used or self.session._running:
            raise RuntimeError("Run consumed or session busy")
        if isinstance(self.agent, RunPlan) and (
            message is not None or self.session.messages
        ):
            raise ValueError("A prepared plan owns its input transcript")
        self.session._running = self._used = True
        try:
            if isinstance(message, str):
                message = Message("user", message)
            self._pending = self.session.messages.copy()
            if message is not None:
                self._pending.append(message)
            result = await asyncio.wait_for(
                self._run(), timeout=self.agent.budget.seconds
            )
            if result.reason == "stop" and isinstance(self.agent, Agent):
                self.session.messages[:] = [
                    replace(item, continuation=None)
                    if item.continuation is not None
                    and not self.session.retain_continuations
                    else item
                    for item in self._pending
                ]
            return result
        except _Revoked:
            return AgentResult(
                reason="revoked", rounds=sum(e.kind == "model" for e in self.events)
            )
        finally:
            self.session._running = False
            self._pending.clear()
            self._reads.clear()

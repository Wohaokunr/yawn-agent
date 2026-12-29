"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from .budget import Exhausted, SharedBudget, accumulate, minimum
from .checkpoint import Checkpoint, Pending, Wait
from .context import ContextOverflow, ContextWindow
from .engine import AgentResult, AgentRound, Budget
from .events import Event, Input, InputKind, Receipt
from .model import Message, ModelError, ModelRequest, Reply
from .team import cancel_and_join
from .tools import (
    CallCheck,
    InvalidToolCall,
    Invocation,
    ReadCache,
    ToolLimits,
    ToolOutput,
    accept_calls,
    call_key,
    parse_batch,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from .model import Model, ToolCall, ToolSpec
    from .tools import Tool


@dataclass(frozen=True, slots=True)
class Agent:
    model: Model
    tools: tuple[Tool, ...] = ()
    budget: Budget = field(default_factory=Budget)

    instructions: str = ""
    window: ContextWindow | None = None
    estimate_input: Callable[[ModelRequest], int] | None = None
    context: Callable[[AgentRound], Awaitable[tuple[Message, ...]]] | None = None
    project: Callable[[Invocation, ToolOutput], str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", tuple(self.tools))
        if len({item.spec.name for item in self.tools}) != len(self.tools):
            raise ValueError("Duplicate tool definition")


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPlan:
    """A prepared model context, e.g. a host-owned multimodal transcript.

    The model callback supplies one reply. The runtime owns validation, dispatch,
    authorization, budgets and correlation. Replay receives only settled calls.
    """

    complete: Callable[[AgentRound], Awaitable[Reply | None]]
    budget: Budget = field(default_factory=Budget)
    execute: Callable[[Invocation], Awaitable[ToolOutput]] | None = None
    replay: Callable[[Reply, tuple[str, ...]], None] | None = None
    preflight: Callable[[Invocation], bool | ToolOutput | dict[str, object]] | None = (
        None
    )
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
    checkpoint: Checkpoint | None = field(default=None, kw_only=True, repr=False)
    uncertain: ToolCall | None = field(init=False, default=None, repr=False)
    _running: bool = field(init=False, default=False, repr=False)
    _epoch: int = field(init=False, default=0, repr=False)

    def reconcile(self, call_id: str) -> None:
        """Release a blocked session after the host verified the external outcome."""
        if self._running or not self.uncertain or self.uncertain.id != call_id:
            raise ValueError("No matching uncertain operation")
        self.uncertain = None

    def clear(self) -> None:
        self._epoch += 1
        self.messages.clear()
        self.uncertain = None
        self.checkpoint = None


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
    active_groups: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    dry_run: bool = field(default=False, kw_only=True)
    shared: SharedBudget | None = field(default=None, kw_only=True)
    _parent: AgentRun | None = field(default=None, init=False, repr=False)
    review: Callable[[Invocation], Wait | None] | None = field(
        default=None, kw_only=True
    )
    _resume: Checkpoint | None = field(default=None, init=False, repr=False)
    _answers: tuple[Pending, ...] = field(default=(), init=False, repr=False)
    _epoch: int = field(default=0, init=False)
    _started: float = field(default=0, init=False)
    _protected_from: int = field(default=0, init=False)
    scope: str = field(default="", kw_only=True, repr=False)
    run_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    result: AgentResult | None = field(default=None, init=False)
    _stream: asyncio.Queue[Event | None] | None = field(
        default=None, init=False, repr=False
    )
    _inputs: list[Input] = field(default_factory=list, init=False, repr=False)
    _last_issue: str = field(default="", init=False, repr=False)
    _repeats: int = field(default=0, init=False)
    _input: int | None = field(default=0, init=False)
    _output: int | None = field(default=0, init=False)
    _step: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)
    events: list[Event] = field(default_factory=list, init=False)
    _used: bool = field(default=False, init=False)
    _tools: dict[str, Tool] = field(init=False, repr=False)
    _offered: dict[str, Tool] = field(default_factory=dict, init=False, repr=False)
    _pending: list[Message] = field(default_factory=list, init=False, repr=False)

    calls: int = field(init=False, default=0)
    _reads: dict[str, tuple[str, int]] = field(
        default_factory=dict, init=False, repr=False
    )
    _round_limit: int = field(init=False, repr=False)
    _plan: RunPlan = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.allowed_tools is not None:
            self.allowed_tools = frozenset(self.allowed_tools)
        if self.review is not None and not isinstance(self.agent, Agent):
            raise ValueError("Prepared plans own their confirmation transactions")
        budget = self.agent.budget
        self._round_limit = budget.rounds
        if isinstance(self.agent, Agent):
            self._tools = {}
            self.activate(*self.active_groups)
            self._plan = RunPlan(
                complete=self._complete,
                execute=self._handle,
                preflight=self._accepts,
                replay=self._append,
                budget=budget,
            )
        else:
            self._plan = self.agent

    def child(
        self, agent: Agent, *, allowed_tools: frozenset[str] = frozenset()
    ) -> AgentRun:
        """Delegate an explicit subset of the parent's bindings, with an empty session."""
        if (
            not self.shared
            or self._closed
            or self.dry_run
            or not isinstance(self.agent, Agent)
        ):
            raise ValueError("Delegation requires a live shared account")
        tools = {t.spec.name: t for t in agent.tools}
        if any(
            name not in self._tools or tools.get(name) is not self._tools[name]
            for name in allowed_tools
        ):
            raise ValueError("Delegation cannot expand the tool set")

        async def current() -> bool:
            return (
                not self._closed
                and not self._redirect()
                and self._epoch == self.session._epoch
                and (self.current is None or await self.current() is True)
            )

        child = AgentRun(
            agent,
            shared=self.shared,
            scope=self.scope,
            allowed_tools=allowed_tools,
            permit=self.permit,
            current=current,
            review=self.review,
            stop_tools=self.stop_tools,
            on_event=self.on_event,
            active_groups=self.active_groups,
        )
        child._parent = self
        return child

    def discover(self, group: str | None = None) -> tuple[ToolSpec, ...]:
        """Return discoverable metadata without changing dispatch authority."""
        if not isinstance(self.agent, Agent):
            return ()
        return tuple(
            t.spec
            for t in self.agent.tools
            if t.discoverable
            and (group is None or t.group == group)
            and (self.allowed_tools is None or t.spec.name in self.allowed_tools)
        )

    def activate(self, *groups: str) -> None:
        """Select optional groups for the next request in registration order."""
        if not isinstance(self.agent, Agent):
            raise ValueError("A prepared plan owns its tool directory")
        self.active_groups = frozenset(groups)
        self._tools = {
            t.spec.name: t
            for t in self.agent.tools
            if (not t.group or t.group in self.active_groups)
            and (self.allowed_tools is None or t.spec.name in self.allowed_tools)
        }

    def _record(self, event: Event, *, retain: bool = True) -> None:
        event = replace(
            event,
            run_id=self.run_id,
            calls=self.calls,
            parent_id=self._parent.run_id if self._parent else "",
        )
        # The compact audit list keeps its original contract. Deltas are transient.
        if retain:
            self.events.append(event)
        if self._stream is not None:
            self._stream.put_nowait(event)
        if self.on_event is not None:
            with suppress(Exception):
                self.on_event(event)

    def _emit(
        self,
        kind: str,
        step: int,
        call: ToolCall | None = None,
        status: str = "",
        tokens: int | None = None,
    ) -> None:
        self._record(
            Event(
                kind,
                step,
                call.id if call else "",
                call.name if call else "",
                status=status,
                tokens=tokens,
            ),
            retain=False,
        )

    @asynccontextmanager
    async def stream(
        self, message: Message | str | None = None
    ) -> AsyncIterator[AsyncIterator[Event]]:
        """Own one run. Closing the context early cancels and joins the producer."""
        if self._used or self._stream is not None:
            raise RuntimeError("Run consumed")
        queue = self._stream = asyncio.Queue()

        async def produce() -> AgentResult:
            try:
                return await self.run(message)
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(produce())

        async def receive() -> AsyncIterator[Event]:
            while (event := await queue.get()) is not None:
                yield event
            await task

        try:
            yield receive()
        finally:
            await cancel_and_join([task])
            self._stream = None

    def steer(
        self, text: str = "", *, kind: InputKind = "note", scope: str = ""
    ) -> Receipt:
        """The run object is the destination. Only its authenticated owner may steer."""
        if not self._used or self._closed or scope != self.scope or self.dry_run:
            raise ValueError("No matching active run")
        if kind not in {"note", "member", "correct", "pause", "cancel", "revoke"}:
            raise ValueError("Invalid steering kind")
        if kind in {"note", "correct", "member"} and not text.strip():
            raise ValueError("Empty input")
        if isinstance(self.agent, RunPlan) and kind not in {"cancel", "revoke"}:
            raise ValueError("Use the plan owner's native transcript")
        receipt = Receipt(self.run_id)
        self._inputs.append(Input(kind, text, receipt))
        return receipt

    def _control(self) -> str:
        for kind in ("revoke", "cancel", "pause"):
            if any(item.kind == kind for item in self._inputs):
                return kind
        return ""

    def _redirect(self) -> bool:
        return any(
            item.kind in {"correct", "cancel", "revoke", "pause"}
            for item in self._inputs
        )

    def _inject(self) -> int:
        for item in self._inputs:
            if item.kind == "member":
                self._pending.append(Message("assistant", "[member data] " + item.text))
            else:
                self._pending.append(Message("user", item.text))
            item.receipt.status = "in_context"
        return len(self._inputs)

    def _consume(self, count: int) -> None:
        for item in self._inputs[:count]:
            item.receipt._settle("processed")
        del self._inputs[:count]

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
        if (
            (self.current is not None and await self.current() is not True)
            or self._control() == "revoke"
            or self._epoch != self.session._epoch
        ):
            raise _Revoked

    def _tools_closed(self) -> bool:
        return self.stop_tools is not None and self.stop_tools()

    async def _publish(self, text: str) -> None:
        await self._authorize()
        if self._redirect():
            return
        if self._stream is not None:
            self._stream.put_nowait(
                Event("text", self._step, run_id=self.run_id, text=text)
            )
        if self.on_text is not None:
            await self.on_text(text)

    def _guards(self) -> tuple[bool, ...]:
        return (
            self.current is not None,
            self.permit is not None,
            self.review is not None,
            self.stop_tools is not None,
        )

    def _binding(self, operations: tuple[ToolCall, ...]) -> tuple[str, ...]:
        return tuple(
            self._tools[c.name].version + self._tools[c.name].spec._schema
            for c in operations
            if c.name in self._tools
        )

    def _park(
        self,
        rounds: int,
        tokens: int | None,
        seen: set[str],
        operations: tuple[ToolCall, ...] = (),
    ) -> AgentResult:
        assert isinstance(self.agent, Agent)
        history = tuple(
            replace(m, continuation=None) if m.continuation is not None else m
            for m in self._pending
        )
        self.session.checkpoint = Checkpoint(
            self.run_id,
            self.scope,
            self.agent.budget,
            rounds,
            self.calls,
            tokens,
            self._input,
            self._output,
            monotonic() - self._started,
            frozenset(seen),
            history,
            self._protected_from,
            operations,
            self._answers,
            self.active_groups,
            self.allowed_tools,
            self._binding(operations),
            self._guards(),
            self.shared.id if self.shared else "",
            self._parent.run_id if self._parent else "",
        )
        waiting = tuple(p for p in self._answers if p.answer is None)
        for p in waiting:
            self._emit("waiting", self._step, p.call, p.wait.kind)
        self._emit("paused", self._step)
        return AgentResult(
            reason="waiting" if waiting else "paused",
            rounds=rounds,
            tokens=tokens,
            waiting=waiting,
        )

    async def resume(self, answers: dict[str, bool | str] | None = None) -> AgentResult:
        """Resume once on a fresh run with freshly bound model, tools and live checks."""
        state = self.session.checkpoint
        if (
            not state
            or self.dry_run
            or not isinstance(self.agent, Agent)
            or state.scope != self.scope
            or state.budget != self.agent.budget
            or state.allowed != self.allowed_tools
            or state.shared_id != (self.shared.id if self.shared else "")
            or state.parent_id != (self._parent.run_id if self._parent else "")
            or any(
                old and not live
                for old, live in zip(state.guards, self._guards(), strict=True)
            )
            or self._used
            or self.session._running
        ):
            raise ValueError("Missing or mismatched checkpoint")
        self.activate(*state.groups)
        if state.binding != self._binding(state.operations) or len(
            state.binding
        ) != len(state.operations):
            raise ValueError("Tool binding changed")
        self._answers = state.respond(answers or {})
        self._resume = state
        self.run_id = state.run_id
        return await self.run()

    async def _request(self, step: AgentRound) -> Reply | None:
        shared = self.shared
        if shared:
            remaining = minimum(step.remaining_tokens, shared.remaining_tokens)
            step = replace(
                step,
                remaining_tokens=remaining,
                remaining_calls=minimum(step.remaining_calls, shared.remaining_calls),
                max_output_tokens=minimum(
                    step.max_output_tokens, remaining, shared.limit.max_output_tokens
                ),
            )
            await self._authorize()
            shared.begin()
        self._record(Event("model", step.index))
        try:
            duration = self.agent.budget.model_seconds
            if shared and (cap := shared.limit.model_seconds) is not None:
                duration = min(duration, cap) if duration is not None else cap
            message = await asyncio.wait_for(self._plan.complete(step), duration)
        except (ContextOverflow, Exhausted):
            raise
        except BaseException:
            if shared:
                shared.settle(None)
            raise
        if shared:
            shared.settle(message)
        return message

    async def _run(self) -> AgentResult:
        budget = self._plan.budget
        state = self._resume
        rounds = state.rounds if state else 0
        tokens: int | None = state.tokens if state else 0
        remaining = budget.tokens - (tokens or 0) if budget.tokens is not None else None
        seen = set(state.seen) if state else set()

        def end(reason: str, text: str = "") -> AgentResult:
            return AgentResult(text, reason == "budget", reason, rounds, tokens)

        async def dispatch(message: Reply, step: AgentRound, batch):
            before = self.calls
            try:
                if terminal := await self._execute(message, step, batch):
                    return end(terminal)
            except Exhausted:
                return end("budget")
            if self._control() == "cancel":
                return end("cancelled")
            if self._answers and not self._redirect():
                return self._park(
                    rounds,
                    tokens,
                    seen,
                    message.tool_calls[self.calls - before :],
                )
            return None

        if state and state.operations:
            await self._authorize()
            self._offered = self._tools
            self._step = rounds - 1
            step = AgentRound(
                self._step,
                False,
                False,
                remaining,
                budget.tool_calls - self.calls
                if budget.tool_calls is not None
                else None,
                current=self.current,
            )
            reply = Reply(tool_calls=state.operations)
            _, batch, reason = self._prepare(reply, step, set())
            if reason:
                return end(reason)
            if outcome := await dispatch(reply, step, batch):
                return outcome

        while rounds < self._round_limit:
            await self._authorize()
            self._step = rounds
            if control := self._control():
                if control == "pause":
                    return self._park(rounds, tokens, seen)
                return end("cancelled")
            injected = self._inject()
            self._emit("context", rounds)
            stopped = self._tools_closed()
            finishing = self._repeats >= 3
            step = AgentRound(
                rounds,
                stopped
                or finishing
                or (not self.dry_run and rounds + 1 == self._round_limit),
                stopped,
                remaining,
                max(0, budget.tool_calls - self.calls)
                if budget.tool_calls is not None
                else None,
                self._publish
                if (self.on_text is not None or self._stream is not None)
                and not self.dry_run
                else None,
                self.current,
                min(
                    (v for v in (remaining, budget.max_output_tokens) if v is not None),
                    default=None,
                ),
            )
            if (
                self.shared
                and self.shared.rounds + 1 >= self.shared.limit.rounds
                and not self.dry_run
            ):
                step = replace(step, final=True)
            try:
                if self.shared and self.shared.limit.tokens is not None:
                    async with self.shared._meter:
                        message = await self._request(step)
                else:
                    message = await self._request(step)
            except Exhausted:
                return end("budget")
            except ContextOverflow:
                return end("context_limit")
            except ModelError as exc:
                if str(exc) != "revoked":
                    raise
                raise _Revoked from exc
            self._emit(
                "model_done",
                rounds,
                status=message.finish if message else "unavailable",
            )
            rounds += 1
            await self._authorize()
            if message is None:
                self._input = self._output = None
                tokens = None
                return end("unavailable")
            self._input = accumulate(self._input, message.input_tokens)
            self._output = accumulate(self._output, message.output_tokens)
            tokens = accumulate(tokens, message.tokens)
            self._emit("budget", step.index, tokens=tokens)
            if message.finish not in {"stop", "tool_calls", "function_call"}:
                return end(message.finish)
            if budget.tokens is not None:
                if tokens is None:
                    return end("usage_missing")
                remaining = budget.tokens - tokens
                if remaining < 0 or (remaining == 0 and message.tool_calls):
                    return end("budget")
            if self.shared and self.shared.limit.tokens is not None:
                if self.shared.tokens is None:
                    return end("usage_missing")
                if self.shared.tokens > self.shared.limit.tokens or (
                    not self.shared.remaining_tokens and message.tool_calls
                ):
                    return end("budget")
            self._consume(injected)
            if self._control() == "cancel":
                return end("cancelled")
            if self._control() == "pause":
                return self._park(rounds, tokens, seen)
            if self._redirect() or (self._inputs and not message.tool_calls):
                continue
            if calls := message.tool_calls:
                for call in calls:
                    self._emit("proposed", step.index, call)
                if step.final and (
                    step.stopped_early
                    or any(call.name not in self._plan.final_tools for call in calls)
                ):
                    return end("budget")
                if self._tools_closed():
                    if self.dry_run:
                        return end("budget")
                    continue
                checks, batch, reason = self._prepare(message, step, seen)
                for check in checks:
                    self._emit("validated", step.index, check.call, check.schema)
                if self.dry_run:
                    for call in calls:
                        self._record(Event("planned", step.index, call.id, call.name))
                    return AgentResult(
                        message.content,
                        reason == "budget",
                        reason or "planned",
                        rounds,
                        tokens,
                        calls,
                        checks,
                    )
                if reason:
                    return end(reason)
                if outcome := await dispatch(message, step, batch):
                    return outcome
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
        context = await self.agent.context(step) if self.agent.context else ()
        self._offered = (
            {}
            if step.final
            or step.remaining_calls == 0
            or self.agent.budget.batch.calls == 0
            else self._tools
        )
        prefix = (
            (Message("system", self.agent.instructions),)
            if self.agent.instructions
            else ()
        )
        messages = (*prefix, *self._pending, *context)
        if self.agent.window:
            selected = self.agent.window.fit(
                messages, protected_from=len(prefix) + self._protected_from
            )
            if selected is not messages:
                retained = {id(m) for m in selected}
                self.forget_reads(
                    {
                        m.call_id
                        for m in messages
                        if m.role == "tool" and id(m) not in retained
                    }
                )
                self._emit("compressed", step.index)
                messages = selected
        request = ModelRequest(
            messages,
            tuple(t.spec for t in self._offered.values()),
            step.remaining_tokens,
            step.on_text,
            step.current,
            step.max_output_tokens,
        )
        if self.agent.estimate_input and step.remaining_tokens is not None:
            estimate = self.agent.estimate_input(request)
            if type(estimate) is not int or estimate < 0:
                raise ValueError("Invalid input estimate")
            available = step.remaining_tokens - estimate
            if available <= 0:
                raise Exhausted
            request = replace(
                request, max_output_tokens=minimum(available, step.max_output_tokens)
            )
        await self._authorize()
        return await self.agent.model.complete(request)

    def _accepts(self, item: Invocation) -> bool:
        tool = self._offered.get(item.call.name)
        return tool is not None and tool.accepts(item.arguments)

    async def _handle(self, item: Invocation) -> ToolOutput:
        assert isinstance(self.agent, Agent)
        tool = self._offered[item.call.name]
        value = await tool.execute(item.arguments)
        output = value if isinstance(value, ToolOutput) else ToolOutput(value)
        if self.agent.project:
            output = replace(output, content=self.agent.project(item, output))
        return output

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
        definition = self._offered.get(name)
        key = (
            self.reads.key(name, item.arguments)
            if self.reads and not (definition and definition.writes)
            else None
        )
        if key is None:
            self._reads.clear()
        elif source := self._reads.get(key):
            assert self.reads is not None
            self._record(Event("reused", item.step.index, item.call.id, name))
            self._progress(item, "reused")
            return ToolOutput(self.reads.duplicate(source[1]))
        self._record(Event("tool", item.step.index, item.call.id, name))
        if self._epoch != self.session._epoch:
            raise _Revoked
        if self._redirect():
            return ToolOutput("Superseded before dispatch.", status="denied")
        assert self._plan.execute is not None
        try:
            result = await self._plan.execute(item)
        except BaseException as exc:
            status = (
                "unknown"
                if definition and definition.writes
                else (
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                )
            )
            if status == "unknown" and self._epoch == self.session._epoch:
                self.session.uncertain = item.call
            self._emit("tool_done", item.step.index, item.call, status)
            if status == "unknown" and isinstance(
                exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)
            ):
                return ToolOutput(
                    "Verify the result before retrying.", status="unknown"
                )
            raise
        if (
            result.status == "unknown"
            and definition
            and self._epoch == self.session._epoch
        ):
            self.session.uncertain = item.call
        self._emit("tool_done", item.step.index, item.call, result.status)
        if key is not None and result.cacheable:
            self._reads[key] = (item.call.id, item.step.index + 1)
        self._progress(
            item,
            "" if result.retryable or result.status == "success" else result.status,
        )
        return result

    def _progress(self, item: Invocation, issue: str) -> None:
        key = (
            issue + call_key(item.call.name, item.arguments)
            if issue and issue != "invalid"
            else ""
        )
        self._repeats = (
            (self._repeats + 1 if key == self._last_issue else 1) if key else 0
        )
        self._last_issue = key

    def _prepare(self, reply: Reply, step: AgentRound, seen: set[str]):
        """A single pure binding/validation pass shared by previews and dispatch."""
        plan, calls = self._plan, reply.tool_calls
        limits = plan.budget.batch
        if self.shared:
            shared_limits = self.shared.limit.batch
            limits = ToolLimits(
                min(limits.calls, shared_limits.calls),
                min(limits.arguments, shared_limits.arguments),
            )
            step = replace(
                step,
                remaining_calls=minimum(
                    step.remaining_calls, self.shared.remaining_calls
                ),
            )
        allowed = (
            self._offered.keys()
            if isinstance(self.agent, Agent)
            else self.allowed_tools
        )
        checks = [
            CallCheck(
                c,
                visible=isinstance(c.name, str) and c.name in allowed
                if allowed is not None
                else None,
            )
            for c in calls
        ]
        batch: list[tuple[Invocation, ToolOutput | None]] = []

        def reject(reason: str = "invalid_calls"):
            return (
                tuple(
                    replace(c, reason="batch_rejected") if c.ready else c
                    for c in checks
                ),
                batch,
                reason,
            )

        if not accept_calls(calls, seen, limits):
            issue = "budget" if len(calls) > limits.calls else "invalid_calls"
            checks = [replace(c, reason=issue) for c in checks]
            return reject(issue)
        if (
            step.remaining_calls is not None
            and len(calls) > step.remaining_calls
            and not plan.control_tools
        ):
            checks = [replace(c, reason="budget") for c in checks]
            return reject("budget")
        if any(c.visible is False for c in checks):
            for i, check in enumerate(checks):
                if check.visible is False:
                    self._record(Event("denied", step.index, check.call.id))
                    checks[i] = replace(check, reason="unavailable")
                else:
                    checks[i] = replace(check, reason="batch_rejected")
            return reject()
        try:
            arguments = parse_batch(calls)
        except InvalidToolCall as exc:
            self._record(Event("invalid", step.index, calls[exc.index].id))
            for i, check in enumerate(checks):
                checks[i] = replace(
                    check, reason="invalid_args" if i == exc.index else "batch_rejected"
                )
            if self.dry_run or plan.repair is None:
                return reject()
            for i, check in enumerate(checks):
                item = Invocation(check.call, {}, step, i, self.calls + i + 1)
                batch.append(
                    (
                        item,
                        ToolOutput(
                            plan.repair(check.call, check.reason), status="invalid"
                        ),
                    )
                )
            return tuple(checks), batch, ""

        invalid = False
        over = False
        rejected = False
        for i, (check, values) in enumerate(zip(checks, arguments, strict=True)):
            call = check.call
            item = Invocation(
                call, values, step, i, self.calls + i + 1, reply.content, values
            )
            decision = plan.preflight(item) if plan.preflight else None
            if isinstance(decision, dict):
                item = replace(item, arguments=decision)
                decision = True
            rejection = None
            if decision is True:
                checks[i] = replace(
                    check, arguments=item.arguments, schema="valid", reason="ready"
                )
            elif isinstance(decision, ToolOutput):
                rejection = decision
                denied = decision.status != "invalid"
                checks[i] = replace(
                    check,
                    rejection=decision,
                    permission="denied" if denied else "unchecked",
                    schema="unchecked" if denied else "invalid",
                    reason="denied" if denied else "invalid_args",
                )
                rejected = True
            elif decision is not None or not self.dry_run:
                checks[i] = replace(check, reason="invalid_args", schema="invalid")
                self._record(Event("invalid", step.index, call.id))
                invalid = True
            if (
                step.remaining_calls is not None
                and i >= step.remaining_calls
                and call.name not in plan.control_tools
            ):
                checks[i] = replace(checks[i], reason="budget")
                if not plan.control_tools or self.dry_run:
                    over = True
                elif rejection is None:
                    assert plan.repair
                    rejection = ToolOutput(plan.repair(call, "budget"), status="denied")
            batch.append((item, rejection))
        if over or invalid:
            return reject("budget" if over else "invalid_calls")
        return (
            tuple(checks),
            batch,
            "invalid_calls" if self.dry_run and rejected else "",
        )

    async def _execute(
        self,
        reply: Reply,
        step: AgentRound,
        batch: list[tuple[Invocation, ToolOutput | None]],
    ) -> str:
        if self._plan.execute is None:
            return "invalid_calls"
        parallel = (
            isinstance(self.agent, Agent)
            and self.permit is None
            and self.current is None
            and self.stop_tools is None
            and self.reads is None
            and self.review is None
            and not self._answers
            and self.agent.project is None
        )
        outputs: list[str] = []
        terminal = ""
        while len(outputs) < len(batch):
            item, rejection = batch[len(outputs)]
            if (
                self._redirect()
                or (self._repeats >= 3 and not step.final)
                or (item.index and self._tools_closed())
            ):
                break
            start = end = len(outputs)
            if parallel:
                while (
                    end < len(batch)
                    and self._offered[batch[end][0].call.name].parallel_safe
                ):
                    end += 1
            if end > start + 1:
                if self.shared:
                    self.shared.claim(end - start)
                tasks = [
                    asyncio.create_task(self._invoke(entry))
                    for entry, _ in batch[start:end]
                ]
                try:
                    pending = set(tasks)
                    while pending:
                        done, pending = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in done:
                            task.result()
                    results = [task.result() for task in tasks]
                except BaseException:
                    await cancel_and_join(tasks)
                    raise
                outputs.extend(output.content for output in results)
                self.calls += len(results)
                if any(output.stop for output in results):
                    terminal = "stopped"
                    break
                continue
            call = item.call
            if rejection is not None:
                self._record(Event("denied", step.index, call.id))
                result = rejection
                self._progress(
                    item,
                    rejection.status if rejection.status != "success" else "denied",
                )
            else:
                self._emit("permission", step.index, call)
                if self.permit is not None and await self.permit(call) is not True:
                    self._record(Event("denied", step.index, call.id))
                    await self._authorize()
                    terminal = "stopped"
                    break
                await self._authorize()
                if (
                    self._tools_closed()
                    or self._redirect()
                    or (isinstance(self.agent, Agent) and call.name not in self._tools)
                ):
                    break
                pending = {p.call.id: p for p in self._answers}
                request = self.review(item) if self.review else None
                approval = pending.pop(call.id, None)
                if approval is not None and (
                    approval.call != call or request != approval.wait
                ):
                    raise _Revoked
                if request is not None and (
                    approval is None or approval.answer is None
                ):
                    requests = [approval or Pending(call, request)]
                    assert self.review
                    for later, _ in batch[start + 1 :]:
                        if previous := pending.get(later.call.id):
                            requests.append(previous)
                        elif needed := self.review(later):
                            requests.append(Pending(later.call, needed))
                    self._answers = tuple(requests)
                    break
                self._answers = tuple(pending.values())
                if approval and approval.answer is False:
                    result = ToolOutput("Request declined.", status="denied")
                    self._emit("denied", step.index, call)
                elif approval and approval.wait.kind != "confirm":
                    assert isinstance(approval.answer, str)
                    result = ToolOutput(approval.answer)
                    self._emit("tool_done", step.index, call, approval.wait.kind)
                else:
                    if self.shared:
                        self.shared.claim(1)
                    result = await self._invoke(item)
            self.calls = item.number
            if rejection is None:
                await self._authorize()
            if self._repeats == 2 and isinstance(self.agent, Agent):
                result = replace(
                    result,
                    content=result.content
                    + "\nSame outcome twice. Change the arguments or finish.",
                )
            outputs.append(result.content)
            if result.stop:
                terminal = (
                    result.status
                    if result.status in {"unknown", "cancelled", "interrupted"}
                    else "stopped"
                )
                break
        await self._replay(reply, outputs)
        return terminal

    async def run(self, message: Message | str | None = None) -> AgentResult:
        if self._used or self.session._running:
            raise RuntimeError("Run consumed or session busy")
        if isinstance(self.agent, RunPlan) and (
            message is not None or self.session.messages
        ):
            raise ValueError("A prepared plan owns its input transcript")
        if self.session.uncertain:
            raise RuntimeError("Verify the previous write and reconcile its call ID")
        if self.session.checkpoint is not self._resume:
            raise RuntimeError("Resume or clear the pending session first")
        self._epoch = self.session._epoch
        self.session._running = self._used = True
        self._started = monotonic()
        state = self._resume
        if state:
            self.calls = state.calls
            self._input, self._output = state.input_tokens, state.output_tokens
            self._started -= state.elapsed
            self.session.checkpoint = None
        self._emit("resumed" if state else "start", state.rounds if state else 0)
        try:
            if isinstance(message, str):
                message = Message("user", message)
            self._pending = (
                list(state.history) if state else self.session.messages.copy()
            )
            self._protected_from = state.protected_from if state else len(self._pending)
            if message is not None:
                self._pending.append(message)
            timeout = self.agent.budget.seconds
            if timeout is not None and state:
                timeout -= state.elapsed
            if self.shared and self.shared.limit.seconds is not None:
                left = self.shared.limit.seconds - (monotonic() - self.shared.started)
                timeout = min(timeout, left) if timeout is not None else left
            result = await asyncio.wait_for(self._run(), timeout=timeout)
            if self._epoch != self.session._epoch:
                raise _Revoked
            if result.reason == "stop" and isinstance(self.agent, Agent):
                self.session.messages[:] = [
                    replace(item, continuation=None)
                    if item.continuation is not None
                    and not self.session.retain_continuations
                    else item
                    for item in self._pending
                ]
            self.result = replace(
                result, input_tokens=self._input, output_tokens=self._output
            )
            return self.result
        except _Revoked:
            self.session.checkpoint = None
            self._emit("revoked", self._step)
            self.result = AgentResult(
                reason="revoked", rounds=sum(e.kind == "model" for e in self.events)
            )
            return self.result
        except BaseException as exc:
            self._emit(
                "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                self._step,
            )
            raise
        finally:
            self._closed = True
            for item in self._inputs:
                item.receipt._settle(
                    "processed"
                    if item.kind == self._control() and self.result
                    else "unconsumed"
                )
            self._inputs.clear()
            self._last_issue = ""
            self._emit(
                "end",
                self._step,
                status=self.result.reason if self.result else "interrupted",
            )
            self.session._running = False
            self._resume = None
            self._answers = ()
            self._pending.clear()
            self._reads.clear()

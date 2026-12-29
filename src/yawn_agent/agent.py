"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field, fields, replace
from hashlib import sha256
from inspect import iscoroutine
from itertools import chain, islice
from time import monotonic
from typing import TYPE_CHECKING, Generic, Literal, TypeVar
from uuid import uuid4

from .batch import Batch, RunPlan, prepare
from .budget import Exhausted, SharedBudget, accumulate
from .checkpoint import Checkpoint, Pending, Wait, WriteReceipt, paired_history
from .context import ContextOverflow, _chars, _History
from .engine import AgentResult, AgentRound, minimum
from .events import Event, Input, InputKind, Receipt, receive
from .model import Message, ModelError, ModelRequest, Reply
from .schema import ArgumentError
from .session import Agent, AgentSession
from .team import bounded, cancel_and_join, run_concurrent
from .tools import (
    CallCheck,
    Invocation,
    OutputError,
    ReadCache,
    ToolContext,
    ToolLimits,
    ToolOutput,
    call_key,
    parse_arguments,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from .engine import Budget
    from .model import ToolCall, ToolSpec
    from .tools import Structured, Tool

T = TypeVar("T")
U = TypeVar("U")


@dataclass
class _Usage:
    """Cumulative task counters. Both checkpoint and result take the same snapshot."""

    rounds: int = 0
    calls: int = 0
    attempts: int | None = 0
    proposals: int = 0
    dispatched: int = 0
    reused: int = 0
    tokens: int | None = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0

    @classmethod
    def restore(cls, state: Checkpoint) -> _Usage:
        return cls(**{f.name: getattr(state, f.name) for f in fields(cls)})

    def settle(self, reply: Reply | ModelError | None) -> None:
        self.attempts = accumulate(self.attempts, reply.attempts if reply else None)
        self.tokens = accumulate(self.tokens, reply.tokens if reply else None)
        self.input_tokens = accumulate(
            self.input_tokens, reply.input_tokens if reply else None
        )
        self.output_tokens = accumulate(
            self.output_tokens, reply.output_tokens if reply else None
        )
        if isinstance(reply, Reply):
            self.proposals += len(reply.tool_calls)


class _Revoked(Exception):
    """Interrupt a live request before publishing more output."""


@dataclass(slots=True)
class AgentRun(Generic[T]):
    agent: Agent[T] | RunPlan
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
    persist: Callable[[Checkpoint], None] | None = field(
        default=None, kw_only=True, repr=False
    )
    _prefix: tuple[Reply, list[str]] | None = field(
        default=None, init=False, repr=False
    )
    _suffix: tuple[ToolCall, ...] = field(default=(), init=False, repr=False)
    _parent: AgentRun | None = field(default=None, init=False, repr=False)
    review: Callable[[Invocation], Wait | None] | None = field(
        default=None, kw_only=True
    )
    _resume: Checkpoint | None = field(default=None, init=False, repr=False)
    _answers: dict[str, Pending] = field(default_factory=dict, init=False, repr=False)
    _epoch: int = field(default=0, init=False)
    _started: float = field(default=0, init=False)
    scope: str = field(default="", kw_only=True, repr=False)
    run_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    result: AgentResult[T] | None = field(default=None, init=False)
    _stream: asyncio.Queue[Event | None] | None = field(
        default=None, init=False, repr=False
    )
    _processed: list[Receipt] = field(default_factory=list, init=False, repr=False)
    _inputs: list[Input] = field(default_factory=list, init=False, repr=False)
    _last_issue: str = field(default="", init=False, repr=False)
    _repairs: int = field(default=0, init=False)
    _repeats: int = field(default=0, init=False)
    _phase: str = field(default="", init=False)
    _since: float = field(default=0, init=False)
    _elapsed: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _step: int = field(default=0, init=False)
    _owner: asyncio.Task | None = field(default=None, init=False, repr=False)
    events: list[Event] = field(default_factory=list, init=False)
    _tools: dict[str, Tool] = field(init=False, repr=False)
    _selected: frozenset[str] = field(default_factory=frozenset, init=False)
    _offered: dict[str, Tool] = field(default_factory=dict, init=False, repr=False)
    _pending: list[Message] = field(default_factory=list, init=False, repr=False)

    _usage: _Usage = field(default_factory=_Usage, init=False, repr=False)
    _reads: dict[str, tuple[str, int]] = field(
        default_factory=dict, init=False, repr=False
    )
    task_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    _writes: list[WriteReceipt] = field(default_factory=list, init=False, repr=False)
    _seen: set[str] = field(default_factory=set, init=False, repr=False)
    _context_rows: tuple[Message, ...] = field(default=(), init=False, repr=False)
    _contract: Structured[T] | None = field(default=None, init=False, repr=False)
    _budget: Budget = field(init=False, repr=False)
    _settled: frozenset[str] = field(default=frozenset(), init=False, repr=False)

    @property
    def settled_tools(self) -> frozenset[str]:
        """Names actually executed successfully and replayed by this RunPlan."""
        return self._settled

    def __post_init__(self) -> None:
        self._epoch = self.session._epoch
        if self.allowed_tools is not None:
            self.allowed_tools = frozenset(self.allowed_tools)
        # A manually constructed run may add guards, never drop the session grant.
        bound = self.session._factory
        if bound is not None:
            options = bound.keywords
            if (
                self.agent is not bound.args[0]
                or self.shared is not options["shared"]
                or any(
                    options[k] is not None and options[k] is not getattr(self, k)
                    for k in ("current", "permit", "review", "persist")
                )
            ):
                raise ValueError("Use the bound session's turn()")
            ceiling = options["allowed_tools"]
            if ceiling is not None and (
                self.allowed_tools is None or not self.allowed_tools <= ceiling
            ):
                raise ValueError("Cannot expand session tools")
        if (self.review or self.persist) and not isinstance(self.agent, Agent):
            raise ValueError("Prepared plans own their confirmation transactions")
        self._budget = self.agent.budget
        if isinstance(self.agent, Agent):
            assert not isinstance(self.agent.output, type)
            self._contract = self.agent.output
            self.activate(*self.active_groups)

    @property
    def calls(self) -> int:
        return self._usage.calls

    def child(
        self,
        agent: Agent[U],
        *,
        allowed_tools: set[str] | frozenset[str] = frozenset(),
        checkpoint: Checkpoint | None = None,
    ) -> AgentRun[U]:
        """Delegate an explicit subset of the parent's bindings, with an empty session."""
        if (
            not self.shared
            or self._closed
            or self.dry_run
            or not isinstance(self.agent, Agent)
        ):
            raise ValueError("Delegation requires a live shared account")
        allowed_tools = frozenset(allowed_tools)
        tools = {t.spec.name: t for t in agent.tools}
        if any(
            name not in self._tools or tools.get(name) is not self._tools[name]
            for name in allowed_tools
        ):
            raise ValueError("Delegation cannot expand the tool set")

        async def current() -> bool:
            return (
                (self.current is None or await self.current() is True)
                and not self._redirect()
                and self._live()
                and all(self._tools.get(name) is tools[name] for name in allowed_tools)
            )

        if self.persist and any(tools[name].writes for name in allowed_tools):
            raise ValueError("A delegated write needs its own durable owner")
        child = AgentRun(
            agent,
            AgentSession(checkpoint=checkpoint),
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
        if self._selected:
            child.activate(
                *self.active_groups, names=tuple(self._selected & allowed_tools)
            )
        child._parent = self
        return child

    def discover(
        self, group: str | None = None, *, query: str = "", limit: int | None = None
    ) -> tuple[ToolSpec, ...]:
        """Return discoverable metadata without changing dispatch authority."""
        if not isinstance(self.agent, Agent):
            return ()
        if len(query) > 128 or (limit is not None and not 1 <= limit <= 200):
            raise ValueError("Invalid tool search bounds")
        if not self._live():
            return ()
        needle = query.casefold()
        matches = (
            t.spec
            for t in self.agent.tools
            if t.discoverable
            and (
                not needle
                or needle in t.spec.name.casefold()
                or needle in t.spec.description.casefold()
            )
            and (group is None or t.group == group)
            and (self.allowed_tools is None or t.spec.name in self.allowed_tools)
        )

        return tuple(
            islice(matches, limit if limit is not None else 10 if query else None)
        )

    def activate(self, *groups: str, names: tuple[str, ...] = ()) -> None:
        """Select optional groups for the next request in registration order."""
        if not isinstance(self.agent, Agent):
            raise TypeError("A prepared plan owns its tool directory")
        self.active_groups = frozenset(groups)
        self._selected = frozenset(names)
        self._reads.clear()
        if not self.active_groups and not names and self.allowed_tools is None:
            self._tools = self.agent._default_tools
            return
        self._tools = {
            t.spec.name: t
            for t in self.agent.tools
            if (
                not t.group
                or t.group in self.active_groups
                or t.spec.name in self._selected
            )
            and (self.allowed_tools is None or t.spec.name in self.allowed_tools)
        }

    def _stage(self, phase: str) -> None:
        if self.on_event is None and self._stream is None:
            return
        now = monotonic()
        if self._phase:
            self._elapsed[self._phase] = (
                self._elapsed.get(self._phase, 0.0) + now - self._since
            )
        self._phase, self._since = phase, now

    async def _record(
        self,
        kind: str,
        step: int,
        call_id: str = "",
        tool: str = "",
        *,
        retain: bool = True,
        status: str = "",
        tokens: int | None = None,
        completed: int | None = None,
        total: int | None = None,
        cancellable: bool | None = None,
    ) -> None:
        event = Event(
            kind,
            step,
            call_id,
            tool,
            status=status,
            tokens=tokens,
            completed=completed,
            total=total,
            cancellable=cancellable,
            run_id=self.run_id,
            phase=self._phase,
            timings=tuple(self._elapsed.items()) if kind == "end" else (),
            attempts=self._usage.attempts,
            proposals=self._usage.proposals,
            dispatched=self._usage.dispatched,
            reused=self._usage.reused,
            calls=self.calls,
            task_id=self.task_id,
            parent_id=self._parent.run_id if self._parent else "",
        )
        # The compact audit list keeps its original contract. Deltas are transient.
        if retain:
            if len(self.events) == 256:
                del self.events[:64]
            self.events.append(event)
        if self._stream is not None:
            await self._stream.put(event)
        if self.on_event is not None:
            with suppress(Exception, asyncio.CancelledError):
                self.on_event(event)

    async def _emit(
        self,
        kind: str,
        step: int,
        call: ToolCall | None = None,
        status: str = "",
        tokens: int | None = None,
    ) -> None:
        if self.on_event is None and self._stream is None:
            return
        await self._record(
            kind,
            step,
            call.id if call else "",
            call.name if call else "",
            status=status,
            tokens=tokens,
            retain=False,
        )

    @asynccontextmanager
    async def stream(
        self,
        message: Message | str | None = None,
        *,
        answers: dict[str, bool | str] | None = None,
        inference_only: bool = False,
    ) -> AsyncIterator[AsyncIterator[Event]]:
        """Own one run. Closing the context early cancels and joins the producer."""
        if self._started or self._stream is not None:
            raise RuntimeError("Run consumed")
        resume = answers is not None or inference_only
        if resume and message is not None:
            raise ValueError("Cannot submit a new task while resuming")
        queue = self._stream = asyncio.Queue(maxsize=32)
        task = asyncio.create_task(
            self.resume(answers, inference_only=inference_only)
            if resume
            else self.run(message)
        )
        try:

            async def visible() -> AsyncIterator[Event]:
                async for event in receive(queue, task):
                    if event.kind not in {"text", "progress"} or (
                        self.session._epoch == self._epoch
                        and self._control() not in {"revoke", "cancel"}
                        and not (self.result and self.result.reason == "cancelled")
                        and not (self.result and self.result.reason == "revoked")
                    ):
                        yield event

            yield visible()
        finally:
            # Detach before cancellation so cleanup cannot block publishing 'end'.
            self._stream = None
            await cancel_and_join([task])

    def steer(
        self, text: str = "", *, kind: InputKind = "note", scope: str = ""
    ) -> Receipt:
        """The run object is the destination. Only its authenticated owner may steer."""
        self._check_steer(text, kind, scope)
        if kind in {"pause", "cancel", "revoke"}:
            for queued in self._inputs:
                if queued.kind == kind:
                    return queued.receipt
        receipt = Receipt(self.run_id)
        self._inputs.append(Input(kind, text, receipt))
        if kind in {"cancel", "revoke"}:
            self._interrupt()
        return receipt

    def _check_steer(self, text: str, kind: InputKind, scope: str) -> None:
        if self.session._running is not self or scope != self.scope or self.dry_run:
            raise ValueError("No matching active run")
        if kind not in {"note", "member", "correct", "pause", "cancel", "revoke"}:
            raise ValueError("Invalid steering kind")
        if kind in {"note", "correct", "member"} and not text.strip():
            raise ValueError("Empty input")
        if isinstance(self.agent, RunPlan) and kind not in {"cancel", "revoke"}:
            raise ValueError("Use the plan owner's native transcript")
        if kind not in {"pause", "cancel", "revoke"} and (
            len(self._inputs) >= 32 or len(text) > 16384
        ):
            raise asyncio.QueueFull

    def _interrupt(self) -> None:
        if self._owner and self._owner is not asyncio.current_task():
            self._owner.cancel()

    def _control(self) -> str:
        if not self._inputs:
            return ""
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
            self._processed.append(item.receipt)
        del self._inputs[:count]

    async def mark_delivered(self, result: AgentResult) -> None:
        """Host acknowledgement only after confirmed delivery of this exact result."""
        if (
            not self._closed
            or result is not self.result
            or result.reason != "stop"
            or (self.current and await self.current() is not True)
            or self.session._epoch != self._epoch
        ):
            raise ValueError("No matching completed delivery")
        for receipt in self._processed:
            receipt.delivered = True
        self._processed.clear()

    def extend_rounds(self, limit: int) -> None:
        """Extend a live run after discovery without changing the reusable definition."""
        if type(limit) is not int or limit < 1:
            raise ValueError("Invalid round limit")
        if isinstance(self.agent, Agent) and limit > self._budget.rounds:
            raise ValueError("Cannot expand an agent budget")
        if limit > self._budget.rounds:
            self._budget = replace(self._budget, rounds=limit)

    def forget_reads(self, call_ids: set[str]) -> None:
        """Allow a fresh read when the original tool output left the context."""
        self._reads = {
            key: source
            for key, source in self._reads.items()
            if source[0] not in call_ids
        }

    @property
    def _closed(self) -> bool:
        return bool(self._started) and self.session._running is not self

    def _live(self) -> bool:
        return (
            not self._closed
            and self._epoch == self.session._epoch
            and self._control() != "revoke"
            and (
                not self._parent
                or (
                    self._parent._live()
                    and not self._parent._redirect()
                    and all(
                        name in self._parent._tools for name in self.allowed_tools or ()
                    )
                )
            )
        )

    async def _authorize(self) -> None:
        if (
            self.current is not None and await self.current() is not True
        ) or not self._live():
            raise _Revoked

    def _tools_closed(self) -> bool:
        return self.stop_tools is not None and self.stop_tools()

    async def _publish(self, text: str) -> None:
        await self._authorize()
        if self._inputs and any(
            i.kind in {"pause", "correct", "cancel", "revoke"}
            and i.receipt.status == "pending"
            for i in self._inputs
        ):
            return
        if self._stream is not None:
            await self._stream.put(
                Event(
                    "text",
                    self._step,
                    run_id=self.run_id,
                    parent_id=self._parent.run_id if self._parent else "",
                    task_id=self.task_id,
                    text=text,
                )
            )
        if self.on_text is not None:
            await self.on_text(text)

    def _guards(self) -> tuple[bool, ...]:
        return (
            self.current is not None,
            self.permit is not None,
            self.review is not None,
            self.stop_tools is not None,
            self.persist is not None,
        )

    def _binding(self, operations: tuple[ToolCall, ...]) -> tuple[str, ...]:
        return tuple(
            self._tools[c.name]._binding for c in operations if c.name in self._tools
        )

    def _contract_key(self) -> str:
        # The host rebinds business predicates and ephemeral context on resume.
        # A plain turn must never resume a task that required validation.
        spec = self._contract
        if spec is None and not self._context_rows:
            return ""
        signature = (
            (
                spec.instructions,
                spec.validate is not None,
                spec.repairs,
                sorted(spec.rules.items()),
            )
            if spec
            else None,
            bool(self._context_rows),
        )
        return sha256(repr(signature).encode()).hexdigest()

    def _snapshot(self, operations: tuple[ToolCall, ...] = ()) -> Checkpoint:
        """Publish only paired history. A failed projection gets a neutral receipt."""
        bound = operations + tuple(w.call for w in self._writes)
        boundary = (
            self._resume.protected_from if self._resume else len(self.session.messages)
        )
        return Checkpoint(
            run_id=self.run_id,
            scope=self.scope,
            budget=self._budget,
            elapsed=monotonic() - self._started,
            seen=frozenset(self._seen),
            history=paired_history(
                chain(() if self._resume else self.session.messages, self._pending),
                boundary,
                self._writes,
                self._prefix,
            ),
            protected_from=boundary,
            operations=operations,
            waiting=tuple(self._answers.values()) if operations else (),
            groups=self.active_groups,
            allowed=self.allowed_tools,
            binding=self._binding(bound),
            guards=self._guards(),
            shared_id=self.shared.id if self.shared else "",
            parent_id=self._parent.run_id if self._parent else "",
            writes=tuple(self._writes),
            repairs=self._repairs,
            selected=self._selected,
            contract=self._contract_key(),
            task_id=self.task_id,
            **vars(self._usage),
        )

    def _save(self, state: Checkpoint) -> None:
        if self.persist:
            outcome = self.persist(state)
            if outcome is not None:
                if iscoroutine(outcome):
                    outcome.close()
                raise ValueError(
                    "Persistence must commit synchronously and return None"
                )

    async def _park(
        self, operations: tuple[ToolCall, ...] = (), batch: Batch | None = None
    ) -> AgentResult[T]:
        await self._authorize()
        self._stage("waiting")
        waiting = tuple(p for p in self._answers.values() if p.answer is None)
        for p in waiting:
            await self._emit("waiting", self._step, p.call, p.wait.kind)
        await self._emit("paused", self._step)

        async def verify_waiting() -> None:
            if batch and waiting:
                proposals = {item.call.id: item for item, _ in batch}
                for pending in waiting:
                    await self._recheck(proposals[pending.call.id], pending.wait, None)
            else:
                await self._authorize()

        # Both the subscriber and the host transaction can change access.
        await verify_waiting()
        if self._control() == "cancel":
            return self._result("cancelled")
        if operations and self._redirect():
            self._answers.clear()
            operations = waiting = ()
        state = self._snapshot(operations)
        self._save(state)
        self.session.checkpoint = state
        if self.persist:
            await verify_waiting()
            if waiting and self._redirect():
                raise _Revoked
        return self._result("waiting" if waiting else "paused", waiting=waiting)

    async def resume(
        self,
        answers: dict[str, bool | str] | None = None,
        *,
        inference_only: bool = False,
    ) -> AgentResult[T]:
        """Resume once on a fresh run with freshly bound model, tools and live checks."""
        state = self.session.checkpoint
        if (
            not state
            or state._spent
            or (
                inference_only
                and state.operations
                and (
                    not state.writes
                    or answers
                    or any(p.wait.kind == "external" for p in state.waiting)
                )
            )
            or self.dry_run
            or not isinstance(self.agent, Agent)
            or state.scope != self.scope
            or self._budget.tightened(state.budget) != self._budget
            or state.allowed != self.allowed_tools
            or state.shared_id != (self.shared.id if self.shared else "")
            or state.parent_id != (self._parent.run_id if self._parent else "")
            or state.guards != self._guards()
            or state.contract != self._contract_key()
            or self._started
            or self.session._running
        ):
            raise ValueError("Missing or mismatched checkpoint")
        if state.groups != self.active_groups or state.selected != self._selected:
            raise ValueError("Tool selection changed")
        bound = state.operations + tuple(w.call for w in state.writes)
        if state.binding != self._binding(bound) or len(state.binding) != len(bound):
            raise ValueError("Tool binding changed")
        if any(p.wait.kind == "external" for p in state.waiting):
            cap = self._budget
            _, left = cap.remaining(
                rounds=state.rounds,
                tool_calls=state.calls,
                tokens=state.tokens,
                seconds=state.elapsed,
            )
            if (
                not left
                or (
                    left.tool_calls is not None
                    and len(state.operations) > left.tool_calls
                )
                or len(state.operations) > cap.batch.calls
                or any(len(c.arguments) > cap.batch.arguments for c in state.operations)
            ):
                raise ValueError(
                    "Verify outstanding external operations before tightening limits"
                )
        if not inference_only:
            self._answers = {p.call.id: p for p in state.respond(answers or {})}
        self._resume = state
        self.task_id = state.task_id
        return await self._start(None, inference_only)

    async def _verify_writes(self) -> None:
        """Re-authorize the original operation before exposing even its receipt."""
        for receipt in self._writes:
            call = receipt.call
            await self._authorize()
            if self.permit and await self.permit(call) is not True:
                raise _Revoked
            await self._authorize()
            raw = parse_arguments(call.arguments)
            item = Invocation(
                call,
                raw,
                AgentRound(receipt.step, False, False),
                0,
                0,
                raw_arguments=raw,
            )
            normalized = self._offered[call.name].normalize(raw)
            if normalized is False:
                raise _Revoked
            item = replace(item, arguments=normalized)
            if self._review(item)[1] != receipt.key:
                raise _Revoked

    async def _request(
        self, step: AgentRound, feedback: Message | None
    ) -> tuple[AgentRound, Reply | None]:
        agent, shared = self.agent, self.shared
        if shared:
            step = shared.offer(step, preview=self.dry_run)
        # Providers may retain a request. Only the pending call owns a live binding.
        owner: AgentRun | None = self
        try:
            if step.on_text or (isinstance(agent, Agent) and step.current):

                async def current() -> bool:
                    if owner is None or not owner._live():
                        return False
                    assert owner.current is not None
                    return (
                        await owner.current() is True
                        and owner is not None
                        and owner._live()
                    )

                async def publish(text: str) -> None:
                    if owner is not None:
                        await owner._publish(text)

                step = replace(
                    step,
                    current=current
                    if step.current and isinstance(agent, Agent)
                    else step.current,
                    on_text=publish if step.on_text else None,
                )
            messages = (
                await self._context(step, feedback) if isinstance(agent, Agent) else ()
            )
            await self._record("model", step.index)
            meter = (
                shared._meter if shared and shared.limit.tokens is not None else None
            )
            if meter:
                self._stage("queue")
            async with meter or nullcontext():
                # Recheck the real offer after preparation and any wait for the meter.
                await self._authorize()
                if shared:
                    step = shared.offer(step, preview=self.dry_run)
                request = (
                    self._model_request(agent, step, messages)
                    if isinstance(agent, Agent)
                    else None
                )
                if shared:
                    shared.begin()
                self._usage.rounds += 1
                self._stage("inference")
                report: Reply | ModelError | None = None
                try:
                    duration = minimum(
                        self._budget.model_seconds,
                        shared.limit.model_seconds if shared else None,
                    )
                    if isinstance(agent, Agent):
                        assert request is not None
                        call = agent.model.complete(request)
                    else:
                        call = agent.complete(step)
                    report = await bounded(call, duration)
                    return step, report
                except ModelError as exc:
                    report = exc
                    if str(exc) == "revoked":
                        raise _Revoked from exc
                    raise
                finally:
                    if shared:
                        shared.settle(report)
                    self._usage.settle(report)
        finally:
            owner = None

    async def _run(self, inference_only: bool) -> AgentResult[T]:
        self._owner = asyncio.current_task()
        budget = self._budget
        state = self._resume
        if self._writes:
            self._offered = self._tools
            await self._verify_writes()
        remaining = None
        if budget.tokens is not None:
            if self._usage.tokens is None:
                return self._result("usage_missing")
            remaining = budget.tokens - self._usage.tokens
            if remaining <= 0:
                return self._result("budget")

        operations = state.operations if state and not inference_only else ()
        feedback = None
        while self._usage.rounds < self._budget.rounds:
            await self._authorize()
            self._step = self._usage.rounds - 1 if operations else self._usage.rounds
            control = self._control()
            if control:
                return (
                    await self._park()
                    if control == "pause"
                    else self._result("cancelled")
                )
            calls_left = (
                max(0, budget.tool_calls - self.calls)
                if budget.tool_calls is not None
                else None
            )
            if operations:
                self._offered = self._tools
                step = AgentRound(
                    self._step,
                    False,
                    False,
                    remaining,
                    calls_left,
                    current=self.current,
                )
                outcome = await self._tools_reply(
                    Reply(tool_calls=operations), step, resumed=True
                )
                if outcome:
                    return outcome
                operations = ()
                continue

            self._stage("prepare")
            injected = self._inject()
            await self._emit("context", self._step)
            stopped = self._tools_closed()
            final = (
                stopped
                or inference_only
                or self._repeats >= 3
                or self._repairs > 0
                or (not self.dry_run and self._step + 1 == self._budget.rounds)
            )
            step = AgentRound(
                self._step,
                final,
                stopped,
                remaining,
                calls_left,
                self._publish
                if (self.on_text is not None or self._stream is not None)
                and not self.dry_run
                and self._contract is None
                else None,
                self.current,
                minimum(remaining, budget.max_output_tokens),
            )
            try:
                step, message = await self._request(step, feedback)
            except Exhausted:
                return self._result("budget")
            except ContextOverflow:
                return self._result("context_limit")
            await self._emit(
                "model_done",
                step.index,
                status=message.finish if message else "unavailable",
            )
            self._stage("authorization")
            await self._authorize()
            if message is None:
                return self._result("unavailable")
            await self._emit("budget", step.index, tokens=self._usage.tokens)
            if message.finish not in {"stop", "tool_calls", "function_call"}:
                return self._result(message.finish)
            if budget.tokens is not None and self._usage.tokens is not None:
                remaining = budget.tokens - self._usage.tokens
            if issue := self._usage_limit(bool(message.tool_calls)):
                return self._result(issue)
            if not message.tool_calls and (
                message.finish != "stop" or not message.content.strip()
            ):
                return self._result(
                    "empty" if message.finish == "stop" else "invalid_calls"
                )
            if self._stream is not None or self.on_event is not None:
                await self._authorize()
            self._consume(injected)
            control = self._control()
            if control:
                return (
                    await self._park()
                    if control == "pause"
                    else self._result("cancelled")
                )
            if self._redirect() or (self._inputs and not message.tool_calls):
                continue
            if message.tool_calls:
                if outcome := await self._tools_reply(message, step):
                    return outcome
                continue
            text = message.content.strip()
            if self.dry_run:
                return self._result("preview", text)
            if not step.final and self.regenerate is not None and self.regenerate(text):
                if remaining == 0:
                    return self._result("budget")
                continue
            value = None
            if output := self._contract:
                try:
                    value = output.parse(text)
                except ArgumentError as error:
                    if (
                        self._repairs >= output.repairs
                        or self._usage.rounds >= self._budget.rounds
                        or remaining == 0
                    ):
                        return self._result("invalid_output")
                    self._repairs += 1
                    feedback = Message("user", str(error))
                    continue
            if isinstance(self.agent, Agent):
                self._pending.append(
                    Message("assistant", text, continuation=message.continuation)
                )
            return self._result("stop", text, value=value)
        return self._result("budget")

    def _usage_limit(self, more: bool) -> str:
        for account in (self._usage, self.shared):
            if account is None:
                continue
            cap = (
                account.limit.tokens
                if isinstance(account, SharedBudget)
                else self._budget.tokens
            )
            if cap is not None:
                if account.tokens is None:
                    return "usage_missing"
                if account.tokens > cap or (account.tokens == cap and more):
                    return "budget"
        return ""

    async def _tools_reply(
        self, message: Reply, step: AgentRound, *, resumed: bool = False
    ) -> AgentResult[T] | None:
        calls = message.tool_calls
        if not resumed:
            for call in calls:
                await self._emit("proposed", step.index, call)
            if step.final and (
                step.stopped_early
                or isinstance(self.agent, Agent)
                or any(call.name not in self.agent.final_tools for call in calls)
            ):
                return self._result("budget")
            if self._tools_closed():
                return self._result("budget") if self.dry_run else None
        checks, batch, reason = await self._prepare(
            message, step, set() if resumed else self._seen
        )
        if self.dry_run:
            for call in calls:
                await self._record("planned", step.index, call.id, call.name)
            return self._result(
                reason or "planned", message.content, planned=calls, checks=checks
            )
        if reason:
            return self._result(reason)
        before = self.calls
        try:
            if terminal := await self._execute(message, step, batch):
                return self._result(terminal)
        except Exhausted:
            return self._result("budget")
        if self._control() == "cancel":
            return self._result("cancelled")
        if self._redirect():
            self._answers.clear()
        if self._answers:
            return await self._park(calls[self.calls - before :], batch)
        return None

    async def _context(
        self, step: AgentRound, feedback: Message | None
    ) -> tuple[Message, ...]:
        assert isinstance(self.agent, Agent)
        context = await self.agent.context(step) if self.agent.context else ()
        prefix = self.agent._prefix
        if self._contract:
            prefix += (Message("system", self._contract.instructions),)
        history = () if self._resume else self.session.messages
        tail = (*self._pending, *context, *self._context_rows)
        if feedback:
            tail += (feedback,)
        window = self.agent.window
        if (
            window
            and not window.summarize
            and isinstance(history, _History)
            and tail
            and tail[0].role == "user"
            and all(
                m.role != "tool" and not m.calls and m.continuation is None
                for m in tail
            )
        ):
            start = history.start(window.chars - sum(map(_chars, prefix + tail)))
            if start is not None:
                if start:
                    await self._emit("compressed", step.index)
                    return (*prefix, *history[start:], *tail)
                return (*prefix, *history, *tail)
        messages = (*prefix, *history, *tail)
        if window:
            selected = window.fit(
                messages,
                protected_from=len(prefix)
                + (self._resume.protected_from if self._resume else len(history)),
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
                await self._emit("compressed", step.index)
                messages = selected
        return messages

    def _model_request(
        self, agent: Agent, step: AgentRound, messages: tuple[Message, ...]
    ) -> ModelRequest:
        self._offered = (
            {}
            if step.final or step.remaining_calls == 0 or self._budget.batch.calls == 0
            else self._tools
        )
        request = ModelRequest(
            messages,
            tuple(t.spec for t in self._offered.values()),
            step.remaining_tokens,
            step.on_text,
            step.current,
            step.max_output_tokens,
        )
        if agent.estimate_input and step.remaining_tokens is not None:
            estimate = agent.estimate_input(request)
            if type(estimate) is not int or estimate < 0:
                raise ValueError("Invalid input estimate")
            available = step.remaining_tokens - estimate
            if available <= 0:
                raise Exhausted
            request = replace(
                request, max_output_tokens=minimum(available, step.max_output_tokens)
            )
        return request

    async def _handle(self, item: Invocation) -> ToolOutput:
        assert isinstance(self.agent, Agent)
        tool = self._offered[item.call.name]
        args = item.arguments
        if tool.context:
            reports = 0
            binding: tuple[AgentRun, Invocation, Tool] | None = (self, item, tool)

            async def report(done: int, total: int, stage: str) -> None:
                nonlocal reports
                if binding is None or reports >= 32:
                    return
                run, invocation, definition = binding
                await run._authorize()
                if binding is not None and not run._redirect():
                    reports += 1
                    await run._record(
                        "progress",
                        invocation.step.index,
                        invocation.call.id,
                        invocation.call.name,
                        status=stage,
                        completed=done,
                        total=total,
                        cancellable=definition._slots is None,
                        retain=False,
                    )

            async def current() -> bool:
                # A transport may have waited for a slot after entering the tool.
                if binding is None:
                    return False
                run, invocation, definition = binding
                call = invocation.call
                return (
                    (run.permit is None or await run.permit(call) is True)
                    and binding is not None
                    and (run.current is None or await run.current() is True)
                    and binding is not None
                    and run._live()
                    and not run._redirect()
                    and not run._tools_closed()
                    and run._tools.get(call.name) is definition
                )

            context = ToolContext(
                self.task_id, self.run_id, item.operation_id, report, current
            )
            args = {**args, tool.context: context}
            try:
                value = await tool.execute(args)
            finally:
                binding = None
        else:
            value = await tool.execute(args)
        return value if isinstance(value, ToolOutput) else ToolOutput(value)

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
        if not outputs:
            return
        if len(outputs) < len(reply.tool_calls):
            # A provider continuation may include additional, unexecuted calls.
            reply = replace(
                reply, tool_calls=reply.tool_calls[: len(outputs)], continuation=None
            )
        self._stage("replay")
        if isinstance(self.agent, Agent):
            self._append(reply, tuple(outputs))
        else:
            assert self.agent.replay is not None
            self.agent.replay(reply, tuple(outputs))
            if self.agent.after_batch is not None:
                await self.agent.after_batch()
                await self._authorize()

    async def _invoke(
        self, item: Invocation, write_key: str = "", review: Wait | None = None
    ) -> ToolOutput:
        name = item.call.name
        definition = self._offered.get(name)
        if definition and definition._slots:
            async with definition._slots:
                return await self._dispatch(item, write_key, review, queued=True)
        return await self._dispatch(item, write_key, review)

    async def _recheck(
        self, item: Invocation, review: Wait | None, key: str | None
    ) -> None:
        if self.permit and await self.permit(item.call) is not True:
            raise _Revoked
        await self._authorize()
        name = item.call.name
        decision, binding = self._review(item)
        if (
            self._tools_closed()
            or decision != review
            or (key is not None and binding != key)
            or (
                isinstance(self.agent, Agent)
                and self._tools.get(name) is not self._offered.get(name)
            )
        ):
            raise _Revoked

    async def _dispatch(
        self,
        item: Invocation,
        write_key: str,
        review: Wait | None,
        *,
        queued: bool = False,
    ) -> ToolOutput:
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
            self._usage.reused += 1
            await self._record("reused", item.step.index, item.call.id, name)
            self._progress(item, "reused")
            return ToolOutput(self.reads.duplicate(source[1]))
        blocked = self._stream is not None and self._stream.full()
        await self._record("tool", item.step.index, item.call.id, name)
        if queued or blocked or self.on_event:
            # Either the subscriber or a synchronous observer may change access.
            await self._recheck(item, review, write_key)
        if not self._live():
            raise _Revoked
        if self._redirect():
            return ToolOutput("Superseded before dispatch.", status="denied")
        self._usage.calls = max(self.calls, item.number)
        if write_key:
            item = replace(item, operation_id=uuid4().hex)
            if self.persist:
                # A crash anywhere after this atomic claim needs target evidence.
                try:
                    self._settle_write(
                        item, write_key, "unknown", review, dispatched=False
                    )
                except BaseException:
                    # No call was made. An interrupted commit must be checked
                    # against the host's durable cursor before recovering.
                    self._writes.pop()
                    raise
                await self._recheck(item, review, write_key)
                if self._redirect():
                    self._settle_write(
                        item, write_key, "not_executed", dispatched=False
                    )
                    return ToolOutput("Superseded before dispatch.", status="denied")
        try:
            self._stage("execute")
            self._usage.dispatched += 1
            if isinstance(self.agent, Agent):
                result = await self._handle(item)
            else:
                assert self.agent.execute is not None
                result = await self.agent.execute(item)
        except OutputError:
            if write_key:
                self._settle_write(item, write_key, "success")
            await self._emit(
                "tool_done", item.step.index, item.call, "projection_failed"
            )
            raise
        except BaseException as exc:
            status = (
                "unknown"
                if definition and definition.writes
                else (
                    "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
                )
            )
            if write_key:
                self._settle_write(item, write_key, "unknown")
            await self._emit("tool_done", item.step.index, item.call, status)
            if status == "unknown" and isinstance(
                exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)
            ):
                return ToolOutput(
                    "Verify the result before retrying.", status="unknown"
                )
            raise
        if write_key and result.status in ("cancelled", "interrupted"):
            result = replace(result, status="unknown")
        if write_key and result.status in ("success", "unknown"):
            self._settle_write(item, write_key, result.status)
        elif write_key and self.persist:
            self._settle_write(item, write_key, "not_executed")
        if isinstance(self.agent, Agent) and self.agent.project:
            result = replace(result, content=self.agent.project(item, result))
        await self._emit("tool_done", item.step.index, item.call, result.status)
        if key is not None and result.cacheable:
            self._reads[key] = (item.call.id, item.step.index + 1)
        self._progress(
            item,
            "" if result.retryable or result.status == "success" else result.status,
        )
        return result

    def _settle_write(
        self,
        item: Invocation,
        key: str,
        status: Literal["success", "unknown", "not_executed"],
        review: Wait | None = None,
        *,
        dispatched: bool = True,
    ) -> None:
        if self._writes and self._writes[-1].id == item.operation_id:
            self._writes[-1] = replace(
                self._writes[-1], status=status, dispatched=dispatched
            )
        else:
            self._writes.append(
                WriteReceipt(
                    item.call,
                    item.step.index,
                    key,
                    status,
                    id=item.operation_id,
                    reference=review.reference if review else "",
                    dispatched=dispatched,
                )
            )
        if self.persist:
            self._save(self._snapshot(self._suffix))

    def _completed(self, key: str, step: int) -> bool:
        if key:
            for receipt in reversed(self._writes):
                if receipt.key == key and receipt.step < step:
                    return receipt.status == "success"
        return False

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

    async def _prepare(
        self, reply: Reply, step: AgentRound, seen: set[str]
    ) -> tuple[tuple[CallCheck, ...], Batch, str]:
        """A single pure binding/validation pass shared by previews and dispatch."""
        self._stage("preflight")
        plan = self.agent if isinstance(self.agent, RunPlan) else None
        limits = self._budget.batch
        if self.shared:
            shared_limits = self.shared.limit.batch
            limits = ToolLimits(
                min(limits.calls, shared_limits.calls),
                min(limits.arguments, shared_limits.arguments),
            )
            # A pending external request already consumed its slot at handoff.
            # Verify the saved suffix against its own limit and claim new work live.
            if not self._answers:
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
        checks, batch, reason = prepare(
            plan,
            reply,
            step,
            seen,
            allowed=allowed,
            tools=self._offered,
            limits=limits,
            offset=self.calls,
            preview=self.dry_run,
        )
        for check in checks:
            if check.reason in {"unavailable", "invalid_args"}:
                await self._record(
                    "denied" if check.reason == "unavailable" else "invalid",
                    step.index,
                    check.call.id,
                )
            await self._emit("validated", step.index, check.call, check.schema)
        return checks, batch, reason

    def _review(self, item: Invocation) -> tuple[Wait | None, str]:
        definition = self._offered.get(item.call.name)
        if not definition:
            return None, ""
        wait = None
        if self.review or definition.confirm:
            before = call_key(item.call.name, item.arguments)
            if definition.confirm:
                wait = definition.confirm(item)
                if not isinstance(wait, Wait) or wait.kind != "confirm":
                    raise ValueError("A write confirmation is required")
                if self.review and self.review(item) not in (None, wait):
                    raise ValueError("Conflicting approval policies")
            elif self.review:
                wait = self.review(item)
            if not self._live() or before != call_key(item.call.name, item.arguments):
                raise _Revoked
        if not definition.writes or (wait and wait.kind == "ask"):
            return wait, ""
        # Keep only a fingerprint of the settled operation, independent of model IDs.
        key = call_key(
            item.call.name,
            {"args": item.arguments, "reference": wait.reference if wait else ""},
        )
        return wait, sha256(key.encode("utf-8", "surrogatepass")).hexdigest()

    async def _reviewed_call(self, item: Invocation, batch: Batch) -> ToolOutput | None:
        """A missing result parks the suffix. Re-evaluate before using any answer."""
        call, step, start = item.call, item.step, item.index
        request, key = self._review(item)
        approval = self._answers.get(call.id)
        if approval is not None and (approval.call != call or request != approval.wait):
            raise _Revoked
        # Distinct positions in the original ordered batch can be intentional
        # (e.g. save, inspect, save). A later model turn cannot replay that batch.
        if self._completed(key, step.index):
            self._answers.pop(call.id, None)
            self._usage.reused += 1
            await self._record("reused", step.index, call.id, call.name)
            self._progress(item, "reused")
            return ToolOutput("Already completed in this run. No new write was made.")
        if request is not None and (approval is None or approval.answer is None):
            if self.shared and not approval and request.kind == "external":
                self.shared.claim(1)
            self._answers[call.id] = approval or Pending(call, request)
            # Never expose a later request before its own permission and
            # budget check. Static local reviews can be answered together.
            if self.permit or self.shared or self.current or self.stop_tools:
                return None
            for later, _ in batch[start + 1 :]:
                if later.call.id in self._answers:
                    continue
                needed, other = self._review(later)
                if needed and not self._completed(other, step.index):
                    # A projected external result must be consumed in order,
                    # never serialized as an unprojected, out-of-order answer.
                    if (
                        needed.kind == "external"
                        and isinstance(self.agent, Agent)
                        and self.agent.project
                    ):
                        break
                    self._answers[later.call.id] = Pending(later.call, needed)
            return None
        self._answers.pop(call.id, None)
        if approval and approval.answer is False:
            result = ToolOutput("Request declined.", status="denied")
            await self._emit("denied", step.index, call)
            self._progress(item, "denied")
        elif approval and approval.wait.kind != "confirm":
            assert isinstance(approval.answer, str)
            result = ToolOutput(approval.answer)
            if key:
                self._usage.calls = item.number
                self._settle_write(
                    replace(item, operation_id=approval.id), key, "success", request
                )
            if (
                approval.wait.kind == "external"
                and isinstance(self.agent, Agent)
                and self.agent.project
            ):
                result = replace(result, content=self.agent.project(item, result))
            await self._emit("tool_done", step.index, call, approval.wait.kind)
            self._progress(item, "")
        else:
            if self.shared:
                self.shared.claim(1)
            result = await self._invoke(item, key, request)
        return result

    async def _execute(
        self,
        reply: Reply,
        step: AgentRound,
        batch: Batch,
    ) -> str:
        if isinstance(self.agent, RunPlan) and self.agent.execute is None:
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
        width = self._budget.batch.parallel
        if self.shared:
            width = min(width, self.shared.limit.batch.parallel)
        successes: set[str] = set()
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
                    end < min(start + width, len(batch))
                    and self._offered[batch[end][0].call.name].parallel_safe
                ):
                    end += 1
            if end > start + 1:
                if self.shared:
                    self.shared.claim(end - start)
                self._usage.calls += end - start
                results = await run_concurrent(
                    self._invoke(entry) for entry, _ in batch[start:end]
                )
                await self._authorize()
                outputs.extend(output.content for output in results)
                if any(output.stop for output in results):
                    terminal = "stopped"
                    break
                continue
            call = item.call
            if rejection is not None:
                await self._record("denied", step.index, call.id)
                result = rejection
                self._usage.calls = item.number
                self._progress(
                    item,
                    rejection.status if rejection.status != "success" else "denied",
                )
            else:
                self._stage("authorization")
                await self._emit("permission", step.index, call)
                if self.permit is not None and await self.permit(call) is not True:
                    await self._record("denied", step.index, call.id)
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
                if self.persist:
                    self._prefix = (reply, outputs)
                    self._suffix = reply.tool_calls[item.index + 1 :]
                dispatched = self._usage.dispatched
                result = await self._reviewed_call(item, batch)
                if result is None:
                    break
                self._usage.calls = item.number
                await self._authorize()
                if (
                    isinstance(self.agent, RunPlan)
                    and result.status == "success"
                    and self._usage.dispatched > dispatched
                ):
                    successes.add(call.name)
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
        self._prefix = None
        if terminal != "unknown":
            self._suffix = ()
        await self._replay(reply, outputs)
        if successes:
            self._settled |= successes
        return terminal

    def _result(
        self,
        reason: str,
        text: str = "",
        *,
        value: T | None = None,
        planned: tuple[ToolCall, ...] = (),
        checks: tuple[CallCheck, ...] = (),
        waiting: tuple[Pending, ...] = (),
    ) -> AgentResult[T]:
        return AgentResult(
            text=text,
            reason=reason,
            value=value,
            planned=planned,
            checks=checks,
            waiting=waiting,
            task_id=self.task_id,
            elapsed=monotonic() - self._started,
            writes=tuple(self._writes) if reason != "revoked" else (),
            **vars(self._usage),
        )

    async def run(self, message: Message | str | None = None) -> AgentResult[T]:
        return await self._start(message, False)

    async def _start(
        self, message: Message | str | None, inference_only: bool
    ) -> AgentResult[T]:
        if self._started or self.session._running:
            raise RuntimeError("Run consumed or session busy")
        if isinstance(self.agent, RunPlan) and (
            message is not None or self.session.messages
        ):
            raise ValueError("A prepared plan owns its input transcript")
        if self.session.uncertain:
            raise RuntimeError(
                "Verify the previous write and reconcile its operation ID"
            )
        if self.session.checkpoint is not self._resume:
            raise RuntimeError("Resume or clear the pending session first")
        if self._epoch != self.session._epoch or self.session._revoked:
            raise ValueError("Session cleared or revoked")
        if self.session._scope is not None and self.scope != self.session._scope:
            raise ValueError("Session scope changed")
        if not self.dry_run:
            self.session._scope = self.scope
        self.session._running = self
        self._started = monotonic()
        self._stage("prepare")
        state = self._resume
        if state:
            self._repairs = state.repairs
            self._usage = _Usage.restore(state)
            state._consume()
            self._writes.extend(state.writes)
            self._seen.update(state.seen)
            self._started -= state.elapsed
            self.session.checkpoint = None
        try:
            await self._emit(
                "resumed" if state else "start", state.rounds if state else 0
            )
            if isinstance(message, str):
                message = Message("user", message)
            if state:
                self._pending = list(state.history)
            if message is not None:
                self._pending.append(message)
            timeout = self._budget.seconds
            if timeout is not None and state:
                timeout -= state.elapsed
            with self.shared.active() if self.shared else nullcontext(None) as left:
                result = await bounded(
                    self._run(inference_only), timeout=minimum(timeout, left)
                )
            if self._stream is not None and result.reason != "stop":
                await self._authorize()
            if not self._live():
                raise _Revoked
            if result.reason == "stop" and isinstance(self.agent, Agent):
                self.session._commit(self._pending, reset=state is not None)
            self.result = result
            return self.result
        except (_Revoked, asyncio.CancelledError) as exc:
            revoked = (
                isinstance(exc, _Revoked)
                or self._control() == "revoke"
                or self._epoch != self.session._epoch
            )
            if revoked and not self.dry_run and self._epoch == self.session._epoch:
                self.session._invalidate()
            why = "revoked" if revoked else "cancelled"
            await self._emit(why, self._step)
            if not revoked and self._control() != "cancel":
                raise
            self.result = self._result(why)
            return self.result
        except BaseException:
            await self._emit("failed", self._step)
            raise
        finally:
            if (
                self._writes
                and self._live()
                and self.session.checkpoint is None
                and (
                    not self.result
                    or self.result.reason not in {"stop", "stopped", "revoked"}
                )
            ):
                self.session.checkpoint = self._snapshot(self._suffix)
            self._owner = None
            for item in self._inputs:
                item.receipt._settle(
                    "processed"
                    if self.result
                    and {
                        "pause": "paused",
                        "cancel": "cancelled",
                        "revoke": "revoked",
                    }.get(item.kind)
                    == self.result.reason
                    else "unconsumed"
                )
            self._inputs.clear()
            self._last_issue = ""
            self.session._running = None
            self._resume = None
            self._answers.clear()
            self._prefix = None
            self._pending.clear()
            self._context_rows = ()
            self._contract = None
            self._reads.clear()
            self._seen.clear()
            self._writes.clear()
            if not self.result or self.result.reason != "stop":
                self._processed.clear()
            self._suffix = ()
            if (
                self.persist
                and self.session.checkpoint
                and not self.result
                and not self.session.uncertain
            ):
                self._save(self.session.checkpoint)
            self._stage(self._phase)
            await self._emit(
                "end",
                self._step,
                status=self.result.reason if self.result else "interrupted",
                tokens=self._usage.tokens,
            )

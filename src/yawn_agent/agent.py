"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from hashlib import sha256
from inspect import isawaitable, iscoroutine
from itertools import chain, islice
from time import perf_counter
from typing import TYPE_CHECKING, Generic, Literal, TypeVar
from uuid import uuid4

from .batch import Batch, Entries, RunPlan, prepare
from .budget import Exhausted, SharedBudget, _Usage
from .checkpoint import (
    Checkpoint,
    Pending,
    Wait,
    WriteReceipt,
    append_exchange,
    paired_history,
)
from .context import ContextOverflow
from .engine import AgentResult, AgentRound, minimum
from .events import Event, Input, InputKind, Receipt, receive
from .model import Message, ModelError, ModelRequest, Reply
from .schema import ArgumentError
from .session import Agent, AgentSession
from .team import _by_deadline, cancel_and_join, run_concurrent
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
    from .team import _Seat
    from .tools import Structured, Tool

T = TypeVar("T")
U = TypeVar("U")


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
    _batch: Batch | None = field(default=None, init=False, repr=False)
    _parent: AgentRun | None = field(default=None, init=False, repr=False)
    review: Callable[[Invocation], Wait | None] | None = field(
        default=None, kw_only=True
    )
    _resume: Checkpoint | None = field(default=None, init=False, repr=False)
    _epoch: int = field(default=0, init=False)
    _started: float = field(default=0, init=False)
    _deadline: float | None = field(default=None, init=False, repr=False)
    scope: str = field(default="", kw_only=True, repr=False)
    run_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    result: AgentResult[T] | None = field(default=None, init=False)
    _stream: asyncio.Queue[Event | None] | None = field(
        default=None, init=False, repr=False
    )
    _processed: list[Receipt] = field(default_factory=list, init=False, repr=False)
    _inputs: list[Input] = field(default_factory=list, init=False, repr=False)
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
        self.session._check_binding(self)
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
        self.session._check_binding(self)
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
            self._phase = phase
            return
        now = perf_counter()
        if self._phase:
            self._elapsed[self._phase] = (
                self._elapsed.get(self._phase, 0.0) + now - self._since
            )
        self._phase, self._since = phase, now

    async def _emit(
        self,
        kind: str,
        call: ToolCall | None = None,
        status: str = "",
        *,
        retain: bool = False,
        call_id: str = "",
        tokens: int | None = None,
        completed: int | None = None,
        total: int | None = None,
        cancellable: bool | None = None,
    ) -> None:
        if not retain and self.on_event is None and self._stream is None:
            return
        event = Event(
            kind,
            self._step,
            call.id if call else call_id,
            call.name if call else "",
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
                permitted = True
                async for event in receive(queue, task):
                    if event.kind in {"text", "progress"}:
                        if permitted and self.current is not None:
                            permitted = await self.current() is True
                        if (
                            not permitted
                            or self.session._epoch != self._epoch
                            or self._control() in {"revoke", "cancel"}
                            or self.result
                            and self.result.reason in {"cancelled", "revoked"}
                        ):
                            continue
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
        kinds = {item.kind for item in self._inputs}
        return next((k for k in ("revoke", "cancel", "pause") if k in kinds), "")

    def _redirect(self) -> bool:
        return bool(self._inputs) and any(
            item.kind not in {"note", "member"} and item.receipt.status == "pending"
            for item in self._inputs
        )

    def _inject(self) -> int:
        for item in self._inputs:
            if item.receipt.status == "in_context":
                continue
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
        self._delivered()

    def _delivered(self) -> None:
        for receipt in self._processed:
            receipt.delivered = True
        self._processed.clear()

    def _forget_reads(self, call_ids: set[str]) -> None:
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
        self._check_time()

    def _check_time(self, model_deadline: float | None = None) -> None:
        deadline = self._deadline
        if model_deadline is not None:
            deadline = minimum(deadline, model_deadline)
        if deadline is not None and perf_counter() >= deadline:
            raise asyncio.TimeoutError

    def _tools_closed(self) -> bool:
        return self.stop_tools is not None and self.stop_tools()

    async def _publish(self, text: str) -> None:
        await self._authorize()
        if self._redirect():
            return
        if self._stream is not None:
            blocked = self._stream.full()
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
            if blocked and self.on_text:
                await self._authorize()
                if self._redirect():
                    return
        if self.on_text is not None:
            await self.on_text(text)

    def _guards(self) -> tuple[bool, ...]:
        return (
            self.current is not None,
            self.permit is not None,
            self.review is not None,
            self.stop_tools is not None,
            self.persist is not None,
            isinstance(self.agent, Agent) and self.agent.project is not None,
        )

    def _binding(
        self,
        operations: tuple[ToolCall, ...],
        history: tuple[Message, ...],
        boundary: int,
    ) -> tuple[str, ...]:
        # Pending calls and receipts need the active directory. Completed reads
        # can come from a group no longer offered to the model.
        keys = [
            t._binding if (t := self._tools.get(call.name)) else ""
            for call in operations
        ]
        for row in history[boundary:]:
            for call in row.calls:
                definition = self._tools.get(call.name)
                if definition is None and isinstance(self.agent, Agent):
                    definition = next(
                        (
                            t
                            for t in self.agent.tools
                            if t.spec.name == call.name
                            and not t.writes
                            and (
                                self.allowed_tools is None
                                or call.name in self.allowed_tools
                            )
                        ),
                        None,
                    )
                keys.append(definition._binding if definition else "")
        return tuple(keys)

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

    def _snapshot(self, *, handoff: bool = False) -> Checkpoint:
        """Publish only paired history. A failed projection gets a neutral receipt."""
        batch = self._batch
        operations, waiting = (), ()
        if batch:
            claimed = None
            if self.shared and not handoff:
                claimed = self._resume.waiting if self._resume else ()
            operations, waiting = batch.remaining(
                self.calls,
                claimed=claimed,
                project=isinstance(self.agent, Agent)
                and self.agent.project is not None,
            )
        boundary = (
            self._resume.protected_from if self._resume else len(self.session.messages)
        )
        history = paired_history(
            chain(
                self._resume.history if self._resume else self.session.messages,
                self._pending,
            ),
            boundary,
            self._writes,
            (batch.reply, batch.outputs) if batch else None,
        )
        return Checkpoint(
            run_id=self.run_id,
            scope=self.scope,
            budget=self._budget,
            elapsed=perf_counter() - self._started,
            seen=frozenset(self._seen),
            history=history,
            protected_from=boundary,
            operations=operations,
            waiting=waiting,
            groups=self.active_groups,
            allowed=self.allowed_tools,
            binding=self._binding(operations, history, boundary),
            guards=self._guards(),
            shared_id=self.shared.id if self.shared else "",
            parent_id=self._parent.run_id if self._parent else "",
            writes=tuple(self._writes),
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

    async def _park(self) -> AgentResult[T]:
        await self._authorize()
        self._stage("waiting")
        batch = self._batch
        waiting = (
            tuple(p for p in batch.answers.values() if p.answer is None)
            if batch and not self._redirect()
            else ()
        )
        for p in waiting:
            await self._emit("waiting", p.call, p.wait.kind)
        await self._emit("paused")

        async def verify_waiting() -> None:
            if batch and waiting:
                proposals = {item.call.id: item for item, _ in batch.items}
                for pending in waiting:
                    await self._recheck(proposals[pending.call.id], pending.wait, None)
            else:
                await self._authorize()

        # Both the subscriber and the host transaction can change access.
        await verify_waiting()
        if self._control() == "cancel":
            return self._result("cancelled")
        if self._redirect():
            waiting = ()
        self._check_time()
        if self.shared and waiting:
            self.shared.check(needs_round=True)
            for p in waiting:
                if p.wait.kind == "external" and not (
                    self._resume and p in self._resume.waiting
                ):
                    self.shared.claim(1)
        state = self._snapshot(handoff=bool(waiting))
        self.session.checkpoint = state
        if self.persist:
            self._stage("persist")
            self._save(state)
            self._stage("waiting")
            await verify_waiting()
            if self._redirect():
                waiting = ()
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
        if "" in state.binding or state.binding != self._binding(
            state.operations, state.history, state.protected_from
        ):
            raise ValueError("Tool binding changed")
        approved = state._answers(answers or {}, self._budget, inference_only)
        return await self._start(None, inference_only, state=state, approved=approved)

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
    ) -> tuple[AgentRound, Reply | None] | None:
        agent, shared = self.agent, self.shared
        if shared:
            step = shared.offer(step, preview=self.dry_run)
        # Providers may retain a request. Only the pending call owns a live binding.
        owner: AgentRun | None = self
        try:
            if step.on_text is not None or step.current is not None or self.reads:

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

                def forget_reads(call_ids: set[str]) -> None:
                    if owner is not None:
                        owner._forget_reads(call_ids)

                step = replace(
                    step,
                    forget_reads=forget_reads if self.reads else None,
                    current=current if step.current is not None else None,
                    on_text=publish if step.on_text else None,
                )
            messages = (
                await self._context(step, feedback) if isinstance(agent, Agent) else ()
            )
            await self._emit("model", retain=True)
            meter = (
                shared._meter if shared and shared.limit.tokens is not None else None
            )
            if meter:
                self._stage("queue")
            async with meter or nullcontext():
                duration = minimum(
                    self._budget.model_seconds,
                    shared.limit.model_seconds if shared else None,
                )
                if duration is None:
                    return await self._infer(step, messages)
                deadline = perf_counter() + duration
                return await _by_deadline(
                    self._infer(step, messages, deadline), deadline
                )
        finally:
            owner = None

    async def _infer(
        self,
        step: AgentRound,
        messages: tuple[Message, ...],
        model_deadline: float | None = None,
    ) -> tuple[AgentRound, Reply | None] | None:
        # Recheck after preparation, queuing and any timed task handoff.
        await self._authorize()
        shared = self.shared
        if shared:
            step = shared.offer(step, preview=self.dry_run)
        request = (
            self._model_request(self.agent, step, messages)
            if isinstance(self.agent, Agent)
            else None
        )
        self._check_time(model_deadline)
        if not self._live():
            raise _Revoked
        if self._redirect():
            return None
        if shared:
            shared.begin()
        self._usage.rounds += 1
        self._stage("inference")
        report: Reply | ModelError | None = None
        try:
            if isinstance(self.agent, Agent):
                assert request is not None
                report = await self.agent.model.complete(request)
            else:
                report = await self.agent.complete(step)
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
            del report  # Break a ModelError -> traceback -> frame cycle.

    async def _run(
        self, inference_only: bool
    ) -> AgentResult[T] | tuple[Message, T | None]:
        self._owner = asyncio.current_task()
        if self._resume:
            self._stage("authorization")
            self._offered = self._tools
            await self._verify_writes()
            if self.permit:
                written = {w.call.id for w in self._writes}
                for row in self._resume.history[self._resume.protected_from :]:
                    for call in row.calls:
                        if (
                            call.id not in written
                            and await self.permit(call) is not True
                        ):
                            raise _Revoked
        feedback = None
        streak: list[str] = []
        while True:
            await self._authorize()
            self._step = self._usage.rounds - int(self._batch is not None)
            control = self._control()
            if control:
                return (
                    await self._park()
                    if control == "pause"
                    else self._result("cancelled")
                )
            remaining, calls_left = self._usage.offer(self._budget)
            if self._batch:
                self._offered = self._tools
                step = AgentRound(
                    self._step,
                    False,
                    False,
                    remaining,
                    calls_left,
                    current=self.current,
                )
                if outcome := await self._tools_reply(self._batch.reply, step, streak):
                    return outcome
                continue

            self._stage("prepare")
            if self._inputs and any(item.kind == "correct" for item in self._inputs):
                streak.clear()
                feedback = None
            injected = self._inject()
            await self._emit("context")
            stopped = self._tools_closed()
            final = (
                stopped
                or inference_only
                or len(streak) >= 3
                or self._usage.repairs > 0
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
                minimum(remaining, self._budget.max_output_tokens),
                settled_tools=self._settled,
            )
            try:
                request = await self._request(step, feedback)
                if request is None:
                    continue
                step, message = request
            except ContextOverflow:
                return self._result("context_limit")
            await self._emit(
                "model_done",
                status=message.finish if message else "unavailable",
            )
            self._stage("authorization")
            await self._authorize()
            if message is None:
                return self._result("unavailable")
            await self._emit("budget", tokens=self._usage.tokens)
            if message.finish not in {"stop", "tool_calls", "function_call"}:
                return self._result(message.finish)
            self._usage.check(self._budget, self.shared, more=bool(message.tool_calls))
            if not message.tool_calls and (
                message.finish != "stop" or not message.content.strip()
            ):
                return self._result(
                    "empty" if message.finish == "stop" else "invalid_calls"
                )
            if self._stream is not None or self.on_event is not None:
                await self._authorize()
            self._consume(injected)
            if self._redirect() or (self._inputs and not message.tool_calls):
                continue
            if message.tool_calls:
                if outcome := await self._tools_reply(message, step, streak):
                    return outcome
                continue
            text = message.content.strip()
            if self.dry_run:
                return self._result("preview", text)
            if not step.final and self.regenerate is not None and self.regenerate(text):
                continue
            value = None
            if output := self._contract:
                self._stage("validate")
                try:
                    value = output.parse(text)
                except ArgumentError as error:
                    if (
                        self._usage.repairs >= output.repairs
                        or self._usage.rounds >= self._budget.rounds
                    ):
                        return self._result(
                            "invalid_output", issue=(error.field, error.rule)
                        )
                    self._usage.repairs += 1
                    feedback = Message("user", str(error))
                    continue
            if isinstance(self.agent, Agent):
                # The final answer stays out of recovery until the host accepts it.
                return Message(
                    "assistant", text, continuation=message.continuation
                ), value
            return self._result("stop", text)

    async def _tools_reply(
        self,
        message: Reply,
        step: AgentRound,
        streak: list[str],
    ) -> AgentResult[T] | None:
        calls = message.tool_calls
        batch = self._batch
        restored = batch is not None
        if batch is None:
            for call in calls:
                await self._emit("proposed", call)
            if step.final and (
                step.stopped_early
                or isinstance(self.agent, Agent)
                or any(call.name not in self.agent.final_tools for call in calls)
            ):
                return self._result("budget")
            if self._tools_closed():
                return self._result("budget") if self.dry_run else None
        checks, items, reason = await self._prepare(message, step, batch)
        if self.dry_run:
            for call in calls:
                await self._emit("planned", call, retain=True)
            return self._result(
                reason or "planned", message.content, planned=calls, checks=checks
            )
        if reason:
            return self._result(reason)
        if batch is None:
            batch = self._batch = Batch(message, {})
        batch.items = items
        terminal, successes = await self._execute(batch, streak)
        if (
            terminal == "unknown"
            and self._writes
            and self._writes[-1].status == "unknown"
        ):
            self.session.checkpoint = self._snapshot()
        if (
            not terminal
            and (restored or batch.outputs or batch.started)
            and len(batch.outputs) < len(batch.items)
            and self._control() == "pause"
        ):
            return await self._park()
        if batch.answers:
            if self._control() == "cancel":
                return self._result("cancelled")
            if terminal:
                return self._result(terminal)
            if (
                not self._redirect()
                or self._control() == "pause"
                or any(p.wait.kind == "external" for p in batch.answers.values())
            ):
                return await self._park()
        if terminal != "unknown" or isinstance(self.agent, RunPlan):
            await self._replay(batch.reply, batch.outputs)
            if successes:
                self._settled |= successes
        self._batch = None
        if terminal:
            return self._result(terminal)
        return self._result("cancelled") if self._control() == "cancel" else None

    async def _context(
        self, step: AgentRound, feedback: Message | None
    ) -> tuple[Message, ...]:
        assert isinstance(self.agent, Agent)
        context = await self.agent.context(step) if self.agent.context else ()
        prefix = self.agent._prefix
        if self._contract:
            prefix += (Message("system", self._contract.instructions),)
        history = self._resume.history if self._resume else self.session.messages
        tail = (*self._pending, *context, *self._context_rows)
        if feedback:
            tail += (feedback,)
        window = self.agent.window
        if not window:
            return (*prefix, *history, *tail)
        selected, compressed = window._select(
            prefix, history, tail, self._resume.protected_from if self._resume else None
        )
        if compressed:
            if self._reads:
                retained = {id(m) for m in selected if m.role == "tool"}
                self._forget_reads(
                    {
                        m.call_id
                        for m in self._pending
                        if m.role == "tool" and id(m) not in retained
                    }
                )
            await self._emit("compressed")
        return selected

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
            agent._specs
            if self._offered is agent._default_tools
            else tuple(t.spec for t in self._offered.values()),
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
                request,
                input_reserve=estimate,
                max_output_tokens=minimum(available, step.max_output_tokens),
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
                    await run._emit(
                        "progress",
                        invocation.call,
                        status=stage,
                        completed=done,
                        total=total,
                        cancellable=definition._slots is None,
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
                self.task_id, self.run_id, item.operation_id, current, _report=report
            )
            args = {**args, tool.context: context}
            try:
                value = await tool.execute(args)
            finally:
                binding = None
        else:
            value = await tool.execute(args)
        return value if isinstance(value, ToolOutput) else ToolOutput(value)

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
            append_exchange(
                self._pending, reply, outputs, continuation=reply.continuation
            )
        else:
            assert self.agent.replay is not None
            commit = self.agent.replay(reply, tuple(outputs))
            if commit is not None:
                limit = await commit
                await self._authorize()
                if limit is not None:
                    if type(limit) is not int or limit < 1:
                        raise ValueError("Invalid round limit")
                    if limit > self._budget.rounds:
                        self._budget = replace(self._budget, rounds=limit)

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
            await self._emit("reused", item.call, retain=True)
            return ToolOutput(self.reads.duplicate(source[1]))
        blocked = self._stream is not None and self._stream.full()
        await self._emit("tool", item.call, retain=True)
        if queued or blocked or self.on_event:
            # Either the subscriber or a synchronous observer may change access.
            await self._recheck(item, review, write_key)
        if not self._live():
            raise _Revoked
        if self._redirect():
            return ToolOutput("Superseded before dispatch.", status="denied")
        self._check_time()
        if self.shared:
            terminal = (
                isinstance(self.agent, RunPlan) and name in self.agent.final_tools
            )
            self.shared.claim(1, final=terminal)
        self._usage.calls += 1
        if self._batch and self._batch.started is not None:
            self._batch.started.add(item.call.id)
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
                    self._writes[-1] = replace(self._writes[-1], status="not_executed")
                    raise
                try:
                    await self._recheck(item, review, write_key)
                    self._check_time()
                    if self.shared:
                        self.shared.check(needs_round=True)
                except BaseException:
                    self._settle_write(
                        item, write_key, "not_executed", dispatched=False
                    )
                    raise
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
                self._settle_write(item, write_key, "success", review)
            await self._emit("tool_done", item.call, "projection_failed")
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
                self._settle_write(item, write_key, "unknown", review)
            await self._emit("tool_done", item.call, status)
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
            self._settle_write(item, write_key, result.status, review)
        elif write_key and self.persist:
            self._settle_write(item, write_key, "not_executed", review)
        if isinstance(self.agent, Agent) and self.agent.project:
            result = await self._project(item, result)
        await self._emit("tool_done", item.call, result.status)
        if key is not None and result.cacheable:
            self._reads[key] = (item.call.id, item.step.index + 1)
        return result

    async def _project(self, item: Invocation, result: ToolOutput) -> ToolOutput:
        assert isinstance(self.agent, Agent) and self.agent.project
        self._stage("project")
        await self._authorize()
        text = self.agent.project(item, result)
        if isawaitable(text):
            text = await text
            await self._authorize()
        return replace(result, content=text)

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
        if self.persist and self._live():
            previous = self._phase
            self._stage("persist")
            self._save(self._snapshot())
            self._stage(previous)

    def _completed(self, key: str, step: int) -> bool:
        if key:
            for receipt in reversed(self._writes):
                if (
                    receipt.key == key
                    and receipt.step < step
                    and receipt.status == "success"
                ):
                    return True
        return False

    async def _prepare(
        self, reply: Reply, step: AgentRound, restored: Batch | None
    ) -> tuple[tuple[CallCheck, ...], Entries, str]:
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
            if not restored or not restored.answers:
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
            self._seen if restored is None else set(),
            allowed=allowed,
            tools=self._offered,
            limits=limits,
            offset=self.calls,
            preview=self.dry_run,
        )
        for check in checks:
            if check.reason in {"unavailable", "invalid_args"}:
                await self._emit(
                    "denied" if check.reason == "unavailable" else "invalid",
                    call_id=check.call.id,
                    retain=True,
                )
            await self._emit("validated", check.call, check.schema)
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
            {
                "args": item.arguments,
                "kind": wait.kind if wait else "",
                "reference": wait.reference if wait else "",
            },
        )
        return wait, sha256(key.encode("utf-8", "surrogatepass")).hexdigest()

    async def _reviewed_call(self, item: Invocation, batch: Batch) -> ToolOutput | None:
        """A missing result parks the suffix. Re-evaluate before using any answer."""
        call, step, start = item.call, item.step, item.index
        request, key = self._review(item)
        approval = batch.answers.get(call.id)
        if approval is not None and (approval.call != call or request != approval.wait):
            raise _Revoked
        # Distinct positions in the original ordered batch can be intentional
        # (e.g. save, inspect, save). A later model turn cannot replay that batch.
        if self._completed(key, step.index):
            self._usage.reused += 1
            await self._emit("reused", call, retain=True)
            return ToolOutput("Already completed in this run. No new write was made.")
        if request is not None and (approval is None or approval.answer is None):
            self._usage.check(self._budget, self.shared, more=True)
            batch.answers[call.id] = approval or Pending(call, request)
            # Never expose a later request before its own permission and
            # budget check. Static local reviews can be answered together.
            if self.permit or self.shared or self.current or self.stop_tools:
                return None
            for later, _ in batch.items[start + 1 :]:
                if later.call.id in batch.answers:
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
                    batch.answers[later.call.id] = Pending(later.call, needed)
            return None
        if approval and approval.answer is False:
            result = ToolOutput("Request declined.", status="denied")
            await self._emit("denied", call)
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
                result = await self._project(item, result)
        else:
            result = await self._invoke(item, key, request)
        return result

    async def _execute(self, batch: Batch, streak: list[str]) -> tuple[str, set[str]]:
        if isinstance(self.agent, RunPlan) and self.agent.execute is None:
            return "invalid_calls", set()
        parallel = (
            isinstance(self.agent, Agent)
            and self.permit is None
            and self.current is None
            and self.stop_tools is None
            and self.reads is None
            and self.review is None
            and not batch.answers
            and self.agent.project is None
        )
        width = self._budget.batch.parallel
        if self.shared:
            width = min(width, self.shared.limit.batch.parallel)
        successes: set[str] = set()
        outputs = batch.outputs
        terminal = ""
        while len(outputs) < len(batch.items):
            item, rejection = batch.items[len(outputs)]
            if (
                self._redirect()
                or (len(streak) >= 3 and not item.step.final)
                or (item.index and self._tools_closed())
            ):
                break
            start = len(outputs)
            end = batch.parallel_end(self._offered, width) if parallel else start
            if end > start + 1:
                batch.started = set()
                results = await run_concurrent(
                    self._invoke(entry) for entry, _ in batch.items[start:end]
                )
                for result in results:
                    # A control can supersede a queued sibling after others start.
                    if batch.items[len(outputs)][0].call.id not in batch.started:
                        break
                    reason = batch.settle(result, streak)
                    terminal = terminal or reason
                else:
                    batch.started = None
                await self._authorize()
                if terminal:
                    break
                continue
            call = item.call
            reused = self._usage.reused
            if rejection is not None:
                await self._emit("denied", call_id=call.id, retain=True)
                result = rejection
                self._usage.calls = item.number
            else:
                self._stage("authorization")
                await self._emit("permission", call)
                if self.permit is not None and await self.permit(call) is not True:
                    await self._emit("denied", call_id=call.id, retain=True)
                    await self._authorize()
                    if call.id in batch.answers:
                        raise _Revoked
                    terminal = "stopped"
                    break
                await self._authorize()
                if (
                    self._tools_closed()
                    or self._redirect()
                    or (isinstance(self.agent, Agent) and call.name not in self._tools)
                ):
                    break
                dispatched = self._usage.dispatched
                try:
                    result = await self._reviewed_call(item, batch)
                except Exhausted as exc:
                    # A competing member may have consumed the remaining offer.
                    # Settle the completed prefix before reporting the refusal.
                    terminal = exc.reason
                    break
                if result is None or (self._redirect() and self.calls < item.number):
                    break
                self._usage.calls = item.number
                if (
                    isinstance(self.agent, RunPlan)
                    and result.status == "success"
                    and self._usage.dispatched > dispatched
                ):
                    successes.add(call.name)
            terminal = batch.settle(
                result,
                streak,
                native=isinstance(self.agent, RunPlan),
                reused=self._usage.reused > reused,
            )
            if rejection is None:
                answer = batch.answers.pop(call.id, None)
                if answer and isinstance(answer.answer, str):
                    await self._emit("tool_done", call, answer.wait.kind)
                await self._authorize()
            if terminal:
                break
        return terminal, successes

    def _result(
        self,
        reason: str,
        text: str = "",
        *,
        value: T | None = None,
        issue: tuple[str, str] | None = None,
        committed: bool = False,
        planned: tuple[ToolCall, ...] = (),
        checks: tuple[CallCheck, ...] = (),
        waiting: tuple[Pending, ...] = (),
    ) -> AgentResult[T]:
        return AgentResult(
            text=text,
            run_id=self.run_id,
            issue=issue,
            reason=reason,
            value=value,
            planned=planned,
            checks=checks,
            waiting=waiting,
            task_id=self.task_id,
            elapsed=perf_counter() - self._started,
            phase=self._phase,
            committed=committed,
            writes=tuple(self._writes)
            if reason not in {"revoked", "timeout", "failed", "cancelled"}
            else (),
            **vars(self._usage),
        )

    async def run(self, message: Message | str | None = None) -> AgentResult[T]:
        return await self._start(message, False)

    def _finish_checkpoint(self, reason: str, seat: _Seat | None) -> None:
        """Seal the current facts before releasing the session and discarding scratch state."""
        pending = self.session.checkpoint
        if (
            pending
            and reason in {"failed", "timeout", "cancelled"}
            and not pending.reconciliation_only
        ):
            # The last persistence or access check can outlive the approval.
            # Retire the old cursor before saving the true elapsed time.
            pending._consume()
            self.session.checkpoint = replace(
                pending, id=uuid4().hex, elapsed=perf_counter() - self._started
            )
        if self.session.checkpoint is None and (self._resume or self._writes):
            if not self._live():
                # External results already received belong to the host even
                # if access expired before their first policy check.
                detached = self._snapshot()._detach(
                    frozenset(name for name, t in self._tools.items() if t.writes)
                )
                if detached.writes:
                    self.session.checkpoint = detached
            elif reason != "stop" and (
                seat is not None or reason != "stopped" or self._batch
            ):
                self.session.checkpoint = self._snapshot()

    async def _start(
        self,
        message: Message | str | None,
        inference_only: bool,
        *,
        seat: _Seat | None = None,
        team_deadline: float | None = None,
        state: Checkpoint | None = None,
        approved: tuple[Pending, ...] = (),
    ) -> AgentResult[T]:
        if isinstance(self.agent, RunPlan) and (
            message is not None or self.session.messages
        ):
            raise ValueError("A prepared plan owns its input transcript")
        self.session._claim(self, state, seat)
        self._started = perf_counter()
        self._deadline = team_deadline
        if self._parent:
            self._deadline = minimum(self._deadline, self._parent._deadline)
        self._stage("prepare")
        try:
            if state:
                self._resume = state
                self.task_id = state.task_id
                self._usage = _Usage.restore(state)
                self._writes.extend(state.writes)
                self._seen.update(state.seen)
                self._started -= state.elapsed
                if state.operations and not inference_only:
                    self._batch = Batch(
                        Reply(tool_calls=state.operations),
                        {p.call.id: p for p in approved},
                    )
            self._step = self._usage.rounds
            await self._emit("resumed" if state else "start")
            if isinstance(message, str):
                message = Message("user", message)
            if message is not None:
                self._pending.append(message)
            if self._budget.seconds is not None:
                self._deadline = minimum(
                    self._deadline, self._started + self._budget.seconds
                )
            with self.shared.active() if self.shared else nullcontext(None) as left:
                if left is not None:
                    self._deadline = minimum(self._deadline, perf_counter() + left)
                # Team already owns a timer for its entire admission window.
                deadline = None if self._deadline == team_deadline else self._deadline
                while True:
                    try:
                        result = await _by_deadline(self._run(inference_only), deadline)
                    except Exhausted as exc:
                        result = self._result(exc.reason)
                    if self.current is not None and (
                        isinstance(result, tuple)
                        or result.reason == "stop"
                        or self._stream
                    ):
                        self._stage("authorization")
                        self._owner = asyncio.current_task()
                        await _by_deadline(self._authorize(), deadline)
                    if not isinstance(result, tuple) or not self._inputs:
                        break
            if not self._live():
                raise _Revoked
            if self._control() == "cancel":
                result = self._result("cancelled")
            if isinstance(result, tuple):
                final, value = result
                self._stage("commit")
                if seat is not None:
                    # Only Team may publish this seat's delta.
                    if self._writes:
                        self.session.checkpoint = self._snapshot()
                    self.session._draft = [*self._pending, final]
                else:
                    rows = (
                        [*state.history, *self._pending, final]
                        if state
                        else [*self._pending, final]
                    )
                    self.session._commit(rows, reset=state is not None)
                result = self._result(
                    "stop", final.text, value=value, committed=seat is None
                )
            self.result = result
            return result
        except (_Revoked, asyncio.CancelledError) as exc:
            revoked = (
                isinstance(exc, _Revoked)
                or self._control() == "revoke"
                or self._epoch != self.session._epoch
            )
            if revoked and not self.dry_run and self._epoch == self.session._epoch:
                self.session._invalidate()
            why = "revoked" if revoked else "cancelled"
            self.result = self._result(why)
            await self._emit(why)
            if not revoked and self._control() != "cancel":
                raise
            return self.result
        except BaseException as error:
            self.result = self._result(
                "timeout"
                if isinstance(error, (asyncio.TimeoutError, TimeoutError))
                else "failed"
            )
            await self._emit("failed")
            raise
        finally:
            reason = self.result.reason if self.result else "interrupted"
            self._finish_checkpoint(reason, seat)
            self._owner = None
            for item in self._inputs:
                final = {
                    "pause": "paused",
                    "cancel": "cancelled",
                    "revoke": "revoked",
                }.get(item.kind)
                if (
                    item.receipt.status == "in_context"
                    and self.session.checkpoint
                    and not self.session.checkpoint.reconciliation_only
                ):
                    item.receipt._settle("checkpointed")
                else:
                    item.receipt._settle(
                        "processed" if final == reason else "unconsumed"
                    )
            self._inputs.clear()
            self.session._running = None
            self._resume = None
            self._batch = None
            self._pending.clear()
            self._context_rows = ()
            self._contract = None
            self._reads.clear()
            self._seen.clear()
            self._writes.clear()
            if reason != "stop":
                self._processed.clear()
            try:
                if (
                    self.persist
                    and self.session.checkpoint
                    and reason in {"failed", "timeout", "cancelled"}
                    and self._phase != "persist"
                    and not self.session.checkpoint.reconciliation_only
                    and not self.session.uncertain
                ):
                    self._stage("persist")
                    self._save(self.session.checkpoint)
            except Exception as error:
                await self._emit("persist_failed", retain=True)
                if isinstance(error.__context__, asyncio.CancelledError):
                    raise error.__context__ from error
                raise
            finally:
                self._stage(self._phase)
                await self._emit("end", status=reason, tokens=self._usage.tokens)

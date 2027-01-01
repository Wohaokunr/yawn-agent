"""An immutable definition, explicit session state and a single-use run."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import InitVar, dataclass, field, replace
from inspect import iscoroutine
from itertools import chain, islice
from time import perf_counter
from typing import TYPE_CHECKING, Generic, TypeVar
from uuid import uuid4

from .batch import Batch, Policy, RunPlan, Selection, review_call
from .budget import SharedBudget, _Usage
from .checkpoint import (
    Checkpoint,
    Pending,
    Wait,
    WriteReceipt,
    append_exchange,
    check_tool_binding,
    corrected,
    output_binding,
    paired_history,
    tool_bindings,
)
from .concurrency import by_deadline, cancel_and_join
from .context import ContextOverflow, evicted_reads
from .engine import AgentResult, AgentRound, Revoked, StopRun, minimum
from .events import Event, EventQueue, Inbox, InputKind, Receipt, Trace, receive
from .integrations import Models
from .model import Message, ModelError, Reply
from .schema import ArgumentError
from .session import SessionState
from .tools import (
    Invocation,
    ReadCache,
    Structured,
    parse_arguments,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from .budget import Budget
    from .definition import Agent
    from .model import ToolCall, ToolSpec
    from .session import Decision
    from .tools import CallCheck, Tool

T = TypeVar("T")
U = TypeVar("U")


class _TextError(ModelError):
    """Keep a host callback failure distinct from similarly named provider errors."""


@dataclass(slots=True)
class AgentRun(Generic[T]):
    agent: Agent[T] | RunPlan
    session: SessionState = field(default_factory=SessionState)
    permit: Callable[[ToolCall], Awaitable[bool]] | None = None
    allowed_tools: frozenset[str] | None = None
    current: Callable[[], Awaitable[bool]] | None = None
    on_text: Callable[[str], Awaitable[None]] | None = None
    stop_tools: Callable[[], bool] | None = None
    regenerate: Callable[[str], bool] | None = None
    reads: ReadCache | None = None
    on_event: Callable[[Event], None] | None = None
    active_groups: InitVar[frozenset[str]] = field(default=frozenset(), kw_only=True)
    dry_run: bool = field(default=False, kw_only=True)
    shared: InitVar[SharedBudget | None] = field(default=None, kw_only=True)
    persist: Callable[[Checkpoint], None] | None = field(
        default=None, kw_only=True, repr=False
    )
    review: Callable[[Invocation], Wait | None] | None = field(
        default=None, kw_only=True
    )
    scope: str = field(default="", kw_only=True, repr=False)
    _parent: AgentRun | None = field(default=None, kw_only=True, repr=False)
    _epoch: object | None = field(init=False, repr=False)
    _models: Models | None = field(default=None, init=False, repr=False)
    _children: dict[asyncio.Future[None], AgentRun] = field(
        default_factory=dict, init=False, repr=False
    )
    _deadline: float | None = field(default=None, init=False, repr=False)
    run_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    task_id: str = field(default="", init=False)
    result: AgentResult[T] | None = field(default=None, init=False)
    events: list[Event] = field(default_factory=list, init=False)
    _inbox: Inbox = field(default_factory=Inbox, init=False, repr=False)
    _selection: Selection = field(init=False, repr=False)
    _context_rows: tuple[Message, ...] = field(default=(), kw_only=True, repr=False)
    _contract: Structured[T] | None = field(default=None, init=False, repr=False)
    usage: _Usage = field(init=False, repr=False)
    settled_tools: frozenset[str] = field(default=frozenset(), init=False)
    _stream: EventQueue | None = field(default=None, init=False, repr=False)

    _limit: InitVar[Budget | None] = field(default=None, kw_only=True)
    _output: InitVar[Structured[T] | type[T] | None] = field(default=None, kw_only=True)

    def __post_init__(
        self,
        active_groups: frozenset[str],
        shared: SharedBudget | None,
        _limit: Budget | None,
        _output: Structured[T] | type[T] | None,
    ) -> None:
        if self.allowed_tools is not None:
            self.allowed_tools = frozenset(self.allowed_tools)
        if (self.review is not None or self.persist is not None) and isinstance(
            self.agent, RunPlan
        ):
            raise ValueError("Prepared plans own their confirmation transactions")
        self.usage = _Usage(
            limit=_limit.tightened(self.agent.budget) if _limit else self.agent.budget,
            shared=shared,
        )
        self._epoch = self.session._validate(self)
        if isinstance(self.agent, RunPlan):
            self._selection = Selection()
        else:
            if self.agent.model is None:
                raise ValueError("Provide a model on the agent or run it in a team")
            contract = _output if _output is not None else self.agent.output
            self._contract = (
                Structured(contract) if isinstance(contract, type) else contract
            )
            groups = frozenset(active_groups)
            self._selection = Selection(
                groups,
                tools=self.agent._directory(groups, frozenset(), self.allowed_tools),
            )

    @property
    def calls(self) -> int:
        return self.usage.calls

    def child(
        self,
        agent: Agent[U],
        *,
        allowed_tools: set[str] | frozenset[str] = frozenset(),
        checkpoint: Checkpoint | None = None,
    ) -> AgentRun[U]:
        """Delegate an explicit subset of the parent's bindings, with an empty session."""
        if (
            not self.usage.shared
            or not self._can_delegate()
            or self.dry_run
            or isinstance(self.agent, RunPlan)
        ):
            raise ValueError("Delegation requires a live shared account")
        self.session._validate(self)
        allowed_tools = frozenset(allowed_tools)
        tools = {t.spec.name: t for t in agent.tools}
        if any(
            name not in self._selection.tools
            or tools.get(name) is not self._selection.tools[name]
            for name in allowed_tools
        ):
            raise ValueError("Delegation cannot expand the tool set")

        if self.persist is not None and any(
            tools[name].writes for name in allowed_tools
        ):
            raise ValueError("A delegated write needs its own durable owner")
        if agent.model is None:
            agent = replace(agent, model=self.agent.model)
        child = AgentRun(
            agent,
            SessionState(checkpoint=checkpoint),
            shared=self.usage.shared,
            scope=self.scope,
            allowed_tools=allowed_tools,
            permit=self.permit,
            current=self._delegating,
            _parent=self,
            review=self.review,
            stop_tools=self.stop_tools,
            on_event=self.on_event,
            active_groups=self._selection.groups,
        )
        if self._selection.names:
            child.activate(
                *self._selection.groups,
                names=tuple(self._selection.names & allowed_tools),
            )
        return child

    def discover(
        self, group: str | None = None, *, query: str = "", limit: int | None = None
    ) -> tuple[ToolSpec, ...]:
        """Return discoverable metadata without changing dispatch authority."""
        if isinstance(self.agent, RunPlan):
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
        if isinstance(self.agent, RunPlan):
            raise TypeError("A prepared plan owns its tool directory")
        chosen, selected = frozenset(groups), frozenset(names)
        self._selection.select(
            chosen,
            selected,
            self.agent._directory(chosen, selected, self.allowed_tools),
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
        if self.session._owns(self) or self.result or self._stream is not None:
            raise RuntimeError("Run consumed")
        resume = answers is not None or inference_only
        if resume and message is not None:
            raise ValueError("Cannot submit a new task while resuming")
        queue = self._stream = EventQueue(maxsize=32)
        task = asyncio.create_task(
            self._start(
                message,
                answers={} if inference_only and answers is None else answers,
                inference_only=inference_only,
                streaming=True,
            )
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
                            or self.session.epoch is not self._epoch
                            or self._inbox.control() in {"revoke", "cancel"}
                            or self.result
                            and self.result.reason in {"cancelled", "revoked"}
                        ):
                            continue
                    yield event

            yield visible()
        finally:
            try:
                if not task.done():
                    # Keep draining while a blocked producer unwinds.
                    # The consumer's cancellation must not cut short provider cleanup.
                    async def drain() -> None:
                        async for _ in receive(queue, task):
                            pass

                    if self.session._owns(self):
                        self._abort()
                    elif self.result is None:
                        task.cancel()  # The producer has not acquired the session yet.
                    await cancel_and_join((), pending=(asyncio.create_task(drain()),))
                elif not task.cancelled():
                    task.exception()
            finally:
                self._stream = None

    def steer(
        self, text: str = "", *, kind: InputKind = "note", scope: str = ""
    ) -> Receipt:
        """The run object is the destination. Only its authenticated owner may steer."""
        self._check_steer(text, kind, scope)
        receipt = self._inbox.put(self.run_id, kind, text, interrupt=True)
        if kind == "revoke" and self.session.epoch is self._epoch:
            self.session._withdraw()
        return receipt

    def _check_steer(self, text: str, kind: InputKind, scope: str) -> None:
        if not self.session._owns(self) or scope != self.scope or self.dry_run:
            raise ValueError("No matching active run")
        if kind not in {"note", "member", "correct", "pause", "cancel", "revoke"}:
            raise ValueError("Invalid steering kind")
        if kind in {"note", "correct", "member"} and not text.strip():
            raise ValueError("Empty input")
        if isinstance(self.agent, RunPlan) and kind not in {"cancel", "revoke"}:
            raise ValueError("Use the plan owner's native transcript")
        if kind not in {"pause", "cancel", "revoke"} and (
            len(self._inbox.queued) >= 32 or len(text) > 16384
        ):
            raise asyncio.QueueFull

    def _abort(self) -> None:
        if self.session._owns(self):
            self._inbox.put(self.run_id, "cancel", "", interrupt=True)

    def _interrupt(self) -> None:
        self._inbox.interrupt()

    async def mark_delivered(self, result: AgentResult) -> None:
        """Host acknowledgement only after confirmed delivery of this exact result."""
        if (
            self.session._owns(self)
            or not self.result
            or result is not self.result
            or result.reason != "stop"
            or (self.current is not None and await self.current() is not True)
            or self.session._validate(self) is not self._epoch
        ):
            raise ValueError("No matching completed delivery")
        self._delivered()

    def _delivered(self) -> None:
        for receipt in self._inbox.processed:
            receipt.delivered = True
        self._inbox.processed.clear()

    async def _delegating(self) -> bool:
        # current is inherited through child(). Each grant is checked once as
        # those callbacks unwind, including after a delayed transport admission.
        return (
            self.current is None or await self.current() is True
        ) and self._can_delegate(ancestors=False)

    def _can_delegate(self, *, ancestors: bool = True) -> bool:
        return (
            self.session._available_to(self)
            and not self._inbox.redirects()
            and self._live(ancestors=ancestors)
        )

    def _live(self, *, ancestors: bool = True) -> bool:
        parent = self._parent
        return (
            (self.result is None or self.session._owns(self))
            and self._epoch is not None
            and self._epoch is self.session.epoch
            and self._inbox.control() != "revoke"
            and (
                parent is None
                or (
                    (self.allowed_tools or frozenset())
                    <= parent._selection.tools.keys()
                    and (not ancestors or parent._can_delegate())
                )
            )
        )

    def _check(self) -> None:
        if not self._live():
            raise Revoked
        if self._deadline is not None and perf_counter() >= self._deadline:
            raise asyncio.TimeoutError

    def _write_names(self) -> frozenset[str]:
        """Scope of external operation receipts, even if a group has since closed."""
        if isinstance(self.agent, RunPlan):
            return frozenset()
        return frozenset(t.spec.name for t in self.agent.tools if t.writes)

    def _guards(self) -> tuple[bool, ...]:
        return (
            self.current is not None,
            self.permit is not None,
            self.review is not None,
            self.stop_tools is not None,
            self.persist is not None,
            not isinstance(self.agent, RunPlan) and self.agent.project is not None,
        )

    def _save(self, state: Checkpoint, trace: Trace) -> None:
        """Leave the trace in persist on error so cleanup never retries the same write."""
        assert self.persist is not None
        previous = trace.phase
        trace.stage("persist")
        outcome = self.persist(state)
        if outcome is not None:
            if iscoroutine(outcome):
                outcome.close()
            raise ValueError("Persistence must commit synchronously and return None")
        trace.stage(previous)

    async def resume(
        self,
        answers: dict[str, bool | str] | None = None,
        *,
        inference_only: bool = False,
    ) -> AgentResult[T]:
        """Validate before the single-use cursor changes hands."""
        return await self._start(
            None, answers=answers or {}, inference_only=inference_only
        )

    def _resume_state(self) -> Checkpoint:
        state = self.session.checkpoint
        if (
            not state
            or self.dry_run
            or isinstance(self.agent, RunPlan)
            or self.usage.limit.tightened(state.budget) != self.usage.limit
            or state.allowed != self.allowed_tools
            or state.guards != self._guards()
            or state.contract
            != output_binding(self._contract, bool(self._context_rows))
            or self.session.busy
        ):
            raise ValueError("Missing or mismatched checkpoint")
        state._check_owner(
            self.scope, self.usage.shared, self._parent.run_id if self._parent else ""
        )
        if (
            state.groups != self._selection.groups
            or state.selected != self._selection.names
        ):
            raise ValueError("Tool selection changed")
        bindings = tool_bindings(
            self._selection.tools,
            self.agent.tools,
            self.allowed_tools,
            state.operations,
            state.history,
            state.protected_from,
        )
        for (name, saved), binding in zip(state._bindings(), bindings, strict=True):
            check_tool_binding(name, saved, binding)
        return state

    async def _verify_history(self, state: Checkpoint, policy: Policy) -> None:
        """Re-authorize the original operation before exposing even its receipt."""
        for receipt in state.writes:
            call = receipt.call
            await policy.authorize()
            definition = self._selection.tools.get(call.name)
            if definition is None:
                raise Revoked
            raw = parse_arguments(call.arguments)
            normalized = definition.normalize(raw)
            if normalized is False:
                raise Revoked
            item = Invocation(
                call,
                normalized,
                AgentRound(receipt.step, False, False),
                receipt.index,
                receipt.number,
                raw_arguments=raw,
            )
            if (
                review_call(item, definition, self.review)[1] != receipt.key
                or not self._live()
            ):
                raise Revoked
            await policy.authorize(call)
            if self._selection.tools.get(call.name) is not definition:
                raise Revoked

        if self.permit is not None:
            await policy.authorize()
            written = {w.call.id for w in state.writes}
            for row in state.history[state.protected_from :]:
                for call in row.calls:
                    if call.id not in written:
                        await policy.authorize(call)

    async def _context(
        self,
        step: AgentRound,
        feedback: Message | None,
        state: Checkpoint | None,
        pending: list[Message],
        trace: Trace,
    ) -> tuple[Message, ...]:
        assert not isinstance(self.agent, RunPlan)
        context = (
            await self.agent.context(step) if self.agent.context is not None else ()
        )
        prefix = self.agent._prefix
        if self._contract:
            prefix += (Message("system", self._contract.instructions),)
        history = state.history if state else self.session.messages
        tail = (*pending, *context, *self._context_rows)
        if feedback:
            tail += (feedback,)
        window = self.agent.window
        if not window:
            return (*prefix, *history, *tail)
        selected, compressed = window._select(
            prefix, history, tail, state.protected_from if state else None
        )
        if compressed:
            if self._selection.sources:
                self._selection.forget(evicted_reads(pending, selected))
            await trace.emit("compressed")
        return selected

    async def _publish(self, text: str, policy: Policy, trace: Trace) -> None:
        await policy.authorize()
        if self._inbox.redirects():
            return
        if trace.queue is not None:
            blocked = trace.queue.full()
            await trace.queue.put(
                Event(
                    "text",
                    trace.step,
                    run_id=trace.run_id,
                    parent_id=trace.parent_id,
                    task_id=trace.task_id,
                    text=text,
                )
            )
            if blocked and self.on_text is not None:
                await policy.authorize()
                if self._inbox.redirects():
                    return
        if self.on_text is not None:
            try:
                await self.on_text(text)
            except Exception as error:
                raise _TextError("on_text") from error

    async def _request(
        self,
        step: AgentRound,
        feedback: Message | None,
        state: Checkpoint | None,
        pending: list[Message],
        policy: Policy,
        trace: Trace,
    ) -> tuple[AgentRound, Reply | None, dict[str, Tool]] | None:
        agent, shared = self.agent, self.usage.shared
        if shared:
            step = shared.offer(step, preview=self.dry_run)
        # Providers may retain a request. Only the pending call owns a live binding.
        try:
            streaming = (
                (self.on_text is not None or trace.queue is not None)
                and not self.dry_run
                and self._contract is None
            )
            if (
                streaming
                or self.current is not None
                or self.reads
                or self.settled_tools
            ):
                binding: tuple[AgentRun, Policy, Trace] | None = (self, policy, trace)

                async def current() -> bool:
                    if binding is None or not binding[0]._live():
                        return False
                    owner = binding[0]
                    assert owner.current is not None
                    return (
                        await owner.current() is True
                        and binding is not None
                        and owner._live()
                        and not owner._inbox.redirects()
                    )

                async def publish(text: str) -> None:
                    if binding:
                        owner, access, publisher = binding
                        await owner._publish(text, access, publisher)

                def forget_reads(call_ids: set[str]) -> None:
                    if binding:
                        binding[1].selection.forget(call_ids)

                step = replace(
                    step,
                    forget_reads=forget_reads if self.reads else None,
                    settled_tools=self.settled_tools,
                    current=current if self.current is not None else None,
                    on_text=publish if streaming else None,
                )
            messages = (
                await self._context(step, feedback, state, pending, trace)
                if not isinstance(agent, RunPlan)
                else ()
            )
            await trace.emit("model", retain=True)
            meter, duration = trace.usage.admission()
            if meter:
                trace.stage("queue")
            async with meter or nullcontext():
                if meter:
                    trace.stage("authorization")
                if duration is None:
                    return await self._infer(policy, trace, step, messages)
                deadline = perf_counter() + duration
                return await by_deadline(
                    self._infer(policy, trace, step, messages, deadline), deadline
                )
        finally:
            binding = None

    async def _infer(
        self,
        policy: Policy,
        trace: Trace,
        step: AgentRound,
        messages: tuple[Message, ...],
        model_deadline: float | None = None,
    ) -> tuple[AgentRound, Reply | None, dict[str, Tool]] | None:
        # Recheck after preparation, queuing and any timed task handoff.
        await policy.authorize()
        shared = self.usage.shared
        if shared:
            step = shared.offer(step, preview=self.dry_run)
        request = None
        offered: dict[str, Tool] = {}
        if not isinstance(self.agent, RunPlan):
            if not step.final and step.remaining_calls != 0:
                offered = self._selection.offer(self.run_id)
            request = self.agent._request(step, messages, offered)
        policy.check()
        if model_deadline is not None and perf_counter() >= model_deadline:
            raise asyncio.TimeoutError
        if self._inbox.redirects():
            return None
        trace.usage.begin()
        trace.stage("inference")
        report: Reply | ModelError | None = None
        try:
            if not isinstance(self.agent, RunPlan):
                assert request is not None and self.agent.model is not None
                assert self._models is not None
                report = await self._models.bind(self.agent.model).complete(request)
            else:
                report = await self.agent.complete(step)
            return step, report, offered
        except ModelError as exc:
            report = exc
            if isinstance(exc, _TextError) and exc.__cause__ is not None:
                raise exc.__cause__ from None
            if str(exc) == "revoked":
                if self._inbox.redirects() and self._live():
                    return None
                raise Revoked from exc
            raise
        finally:
            trace.usage.settle(report)
            del report  # Break a ModelError -> traceback -> frame cycle.

    async def _accept_reply(
        self, message: Reply | None, policy: Policy, trace: Trace
    ) -> Reply:
        await trace.emit(
            "model_done", status=message.finish if message else "unavailable"
        )
        trace.stage("authorization")
        await policy.authorize()
        if message is None:
            raise StopRun("unavailable")
        await trace.emit("budget")
        if message.finish not in {"stop", "tool_calls", "function_call"}:
            raise StopRun(message.finish)
        trace.usage.check(more=bool(message.tool_calls))
        if not message.tool_calls and (
            message.finish != "stop" or not message.content.strip()
        ):
            raise StopRun("empty" if message.finish == "stop" else "invalid_calls")
        if trace.observed:
            await policy.authorize()
        return message

    async def _replay(
        self,
        reply: Reply,
        outputs: list[str],
        pending: list[Message],
        policy: Policy,
        trace: Trace,
    ) -> None:
        if not outputs:
            return
        if len(outputs) < len(reply.tool_calls):
            # A provider continuation may include additional, unexecuted calls.
            reply = replace(
                reply, tool_calls=reply.tool_calls[: len(outputs)], continuation=None
            )
        trace.stage("replay")
        if not isinstance(self.agent, RunPlan):
            append_exchange(pending, reply, outputs, continuation=reply.continuation)
        else:
            assert self.agent.replay is not None
            commit = self.agent.replay(reply, tuple(outputs))
            limit = await commit if commit is not None else None
            await policy.authorize()
            trace.usage.extend(limit)

    async def _park(
        self,
        log: Transcript,
        policy: Policy,
        trace: Trace,
    ) -> tuple[Pending, ...]:
        batch, state = log.batch, log.previous
        await policy.authorize()
        trace.stage("waiting")
        waiting = (
            tuple(p for p in batch.answers.values() if p.answer is None)
            if batch and not self._inbox.redirects()
            else ()
        )
        for p in waiting:
            await trace.emit("waiting", p.call, p.wait.kind)
        await trace.emit("paused")

        async def verify() -> None:
            if not waiting or not batch:
                await policy.authorize()
                return
            proposals = {item.call.id: item for item, _ in batch.items}
            for p in waiting:
                await batch.verify(proposals[p.call.id], p.wait, None, policy)

        await verify()
        if self._inbox.control() == "cancel":
            raise StopRun("cancelled")
        if self._inbox.redirects():
            waiting = ()
        trace.usage.handoff(waiting, state)
        saved = self._snapshot(log, trace, handoff=bool(waiting))
        self.session._park(saved)
        if self.persist is not None:
            self._save(saved, trace)
            await verify()
        # The final save is still part of the handoff. It can revoke the grant
        # or consume the last of its time before the host sees an approval.
        sealed = self.session._seal(
            elapsed=perf_counter() - log.started,
            corrected=self._inbox.correcting(),
            handoff=True,
        )
        if self.persist is not None and sealed:
            self._save(sealed, trace)
            if waiting and not self._inbox.redirects():
                await verify()
        return () if self._inbox.redirects() else waiting

    def _snapshot(
        self, log: Transcript, trace: Trace, *, handoff: bool = False
    ) -> Checkpoint:
        agent = self.agent
        assert not isinstance(agent, RunPlan)
        selection = self._selection
        operations, waiting, indices = (), (), ()
        if batch := log.batch:
            state = log.previous
            claimed = None
            if self.usage.shared and not handoff:
                claimed = state.waiting if state else ()
            operations, waiting, indices = batch.remaining(
                trace.usage.calls,
                claimed=claimed,
                project=agent.project is not None,
            )
        history, boundary = log.history(self.session.messages)
        return Checkpoint(
            run_id=self.run_id,
            scope=self.scope,
            budget=self.usage.limit,
            elapsed=perf_counter() - log.started,
            seen=frozenset(log.seen),
            history=history,
            protected_from=boundary,
            operations=operations,
            indices=indices,
            waiting=corrected(waiting) if self._inbox.correcting() else waiting,
            groups=selection.groups,
            selected=selection.names,
            allowed=self.allowed_tools,
            binding=tool_bindings(
                selection.tools,
                agent.tools,
                self.allowed_tools,
                operations,
                history,
                boundary,
            ),
            guards=self._guards(),
            shared_id=self.usage.shared.id if self.usage.shared else "",
            parent_id=trace.parent_id,
            writes=tuple(log.writes),
            contract=output_binding(self._contract, bool(self._context_rows)),
            task_id=self.task_id,
            **trace.usage.totals(),
        )

    async def run(self, message: Message | str | None = None) -> AgentResult[T]:
        return await self._start(message)

    async def _start(
        self,
        message: Message | str | None,
        *,
        decision: Decision | None = None,
        models: Models | None = None,
        team_deadline: float | None = None,
        answers: dict[str, bool | str] | None = None,
        inference_only: bool = False,
        streaming: bool = False,
    ) -> AgentResult[T]:
        if self.result or (not streaming and self._stream is not None):
            raise RuntimeError("Run consumed")
        session, inbox, usage = self.session, self._inbox, self.usage
        if isinstance(self.agent, RunPlan):
            if message is not None or session.messages:
                raise ValueError("A prepared plan owns its input transcript")
            plan, project = self.agent, None
        else:
            if (
                self.allowed_tools is not None
                and not self._selection.tools.keys() <= self.allowed_tools
            ):
                raise ValueError("Tool selection exceeds the current grant")
            plan, project = None, self.agent.project

        state = self._resume_state() if answers is not None else None
        approved = (
            state._answers(answers or {}, usage.limit, inference_only) if state else ()
        )
        log = Transcript(state)
        if state and state.operations and not inference_only:
            log.batch = Batch(
                Reply(tool_calls=state.operations),
                self._selection.tools,
                answers={p.call.id: p for p in approved},
                indices=state.indices,
            )
        session._claim(self, self._epoch, state, decision)
        if state:
            usage.restore(state)
        self.task_id = state.task_id if state else uuid4().hex
        trace = Trace(
            self.run_id,
            self.task_id,
            self._parent.run_id if self._parent else "",
            usage,
            self.events,
            self.on_event,
            self._stream,
            step=usage.rounds,
        )
        trace.stage("prepare")
        inbox.worker = asyncio.current_task()
        joined = None
        if self._parent and self._parent._models is not None:
            models = self._parent._models
            # A host task can keep working after child.run(). Join only this run.
            joined = asyncio.get_running_loop().create_future()
            self._parent._children[joined] = self
        self._models = models or Models()
        try:
            await trace.emit("resumed" if state else "start")
            if message is not None:
                log.pending.append(
                    Message("user", message) if isinstance(message, str) else message
                )
            with usage.shared.active() if usage.shared else nullcontext(None) as left:
                deadline = team_deadline
                if self._parent:
                    deadline = minimum(deadline, self._parent._deadline)
                if usage.limit.seconds is not None:
                    deadline = minimum(deadline, log.started + usage.limit.seconds)
                if left is not None:
                    deadline = minimum(deadline, perf_counter() + left)
                self._deadline = deadline
                policy = Policy(
                    self._check,
                    self._selection,
                    self.current,
                    self.permit,
                    self.review,
                    self.stop_tools,
                    deadline,
                    inbox,
                    plan,
                    project,
                    self.reads,
                    decision.failures if decision else None,
                )
                timer = None if deadline == team_deadline else deadline
                while True:
                    try:
                        outcome = await by_deadline(
                            self._advance(log, policy, trace, inference_only),
                            timer,
                            control=inbox,
                        )
                    except StopRun as exc:
                        outcome = log.result(trace, exc.reason)
                    # A timed join yields to other tasks even with synchronous validation.
                    if self.current is not None and (
                        isinstance(outcome, tuple) or outcome.completed or trace.queue
                    ):
                        trace.stage("authorization")
                        await by_deadline(policy.authorize(), timer, control=inbox)
                    if not isinstance(outcome, tuple) or not inbox.queued:
                        break
            if not self._live():
                raise Revoked
            if inbox.control() == "cancel":
                outcome = log.result(trace, "cancelled")
            if isinstance(outcome, tuple):
                final, value = outcome
                trace.stage("commit")
                if decision and log.writes:
                    session._park(self._snapshot(log, trace))
                session._publish(log.pending, final, state)
                outcome = log.result(
                    trace, "stop", final.text, value=value, committed=decision is None
                )
            self.result = outcome
        except (Revoked, asyncio.CancelledError) as exc:
            revoked = (
                isinstance(exc, Revoked)
                or inbox.control() == "revoke"
                or self._epoch is not session.epoch
            )
            if revoked and not self.dry_run and self._epoch is session.epoch:
                session._withdraw()
            why = "revoked" if revoked else "cancelled"
            self.result = log.result(trace, why)
            await trace.emit(why)
            if not revoked and inbox.control() != "cancel":
                raise
        except BaseException as error:
            self.result = log.result(
                trace,
                "timeout"
                if isinstance(error, (asyncio.TimeoutError, TimeoutError))
                else "failed",
            )
            if trace.phase == "persist":
                await trace.emit("persist_failed", retain=True)
            await trace.emit("failed")
            raise
        finally:
            try:
                await self._finish(log, trace, decision)
            finally:
                active, self._models = self._models, None
                if joined is not None:
                    assert self._parent is not None
                    del self._parent._children[joined]
                    joined.set_result(None)
                elif models is None:
                    await active.aclose()
        return self.result

    async def _advance(
        self,
        log: Transcript,
        policy: Policy,
        trace: Trace,
        inference_only: bool,
    ) -> AgentResult[T] | tuple[Message, T | None]:
        inbox, usage, state = self._inbox, trace.usage, log.previous
        if state:
            trace.stage("authorization")
            await self._verify_history(state, policy)
        streak: list[str] = []
        feedback = None
        while True:
            await policy.authorize()
            batch = log.batch
            trace.step = usage.rounds - int(batch is not None)
            control = inbox.control()
            if control == "cancel":
                return log.result(trace, "cancelled")
            if control == "pause":
                break
            if batch:
                step = usage.offer(resuming=True)
            else:
                trace.stage("prepare")
                if inbox.correcting():
                    streak.clear()
                    feedback = None
                injected = inbox.inject(log.pending)
                await trace.emit("context")
                step = usage.offer(
                    final=inference_only or len(streak) >= 3,
                    stopped=policy.closed(),
                    preview=self.dry_run,
                )
                try:
                    request = await self._request(
                        step, feedback, state, log.pending, policy, trace
                    )
                except ContextOverflow:
                    return log.result(trace, "context_limit")
                if request is None:
                    continue
                step, reply, offered = request
                reply = await self._accept_reply(reply, policy, trace)
                inbox.consume(injected)
                if inbox.redirects() or (inbox.queued and not reply.tool_calls):
                    continue
                if not reply.tool_calls:
                    text = reply.content.strip()
                    if self.dry_run:
                        return log.result(trace, "preview", text)
                    if (
                        not step.final
                        and self.regenerate is not None
                        and self.regenerate(text)
                    ):
                        continue
                    value = None
                    if output := self._contract:
                        trace.stage("validate")
                        try:
                            value = output.parse(text)
                        except ArgumentError as error:
                            if not usage.repair(output.repairs):
                                return log.result(
                                    trace,
                                    "invalid_output",
                                    issue=(error.field, error.rule),
                                )
                            feedback = Message("user", str(error))
                            continue
                    if policy.plan:
                        return log.result(trace, "stop", text)
                    return Message(
                        "assistant", text, continuation=reply.continuation
                    ), value
                for call in reply.tool_calls:
                    await trace.emit("proposed", call)
                if step.final and (
                    step.stopped_early
                    or not policy.plan
                    or any(
                        c.name not in policy.plan.final_tools for c in reply.tool_calls
                    )
                ):
                    raise StopRun("budget")
                if policy.closed():
                    if self.dry_run:
                        raise StopRun("budget")
                    continue
                batch = Batch(reply, offered)
            outcome = await self._process(log, step, batch, streak, policy, trace)
            if outcome:
                return outcome
            if log.batch:
                break
        waiting = await self._park(log, policy, trace)
        return log.result(trace, "waiting" if waiting else "paused", waiting=waiting)

    async def _process(
        self,
        log: Transcript,
        step: AgentRound,
        batch: Batch,
        streak: list[str],
        policy: Policy,
        trace: Trace,
    ) -> AgentResult[T] | None:
        checks, reason, width = await batch.prepare(
            policy,
            step,
            log.seen,
            trace,
            allowed=self.allowed_tools,
            preview=self.dry_run,
        )
        if self.dry_run:
            for call in batch.reply.tool_calls:
                await trace.emit("planned", call, retain=True)
            return log.result(
                trace,
                reason or "planned",
                batch.reply.content,
                planned=batch.reply.tool_calls,
                checks=checks,
            )
        if reason:
            raise StopRun(reason)
        # Only an accepted proposal can become a recoverable suffix.
        log.batch = batch

        def persist() -> None:
            if self._live():
                self._save(self._snapshot(log, trace), trace)

        terminal, successes = await batch.execute(
            policy,
            trace,
            streak,
            width,
            log.writes,
            persist if self.persist is not None else None,
        )
        control = self._inbox.control()
        if terminal == "unknown" and log.writes and log.writes[-1].status == "unknown":
            self.session._park(self._snapshot(log, trace))
        if batch.answers and (terminal or control == "cancel"):
            raise StopRun(terminal or "cancelled")
        if (
            not terminal
            and control == "pause"
            and (batch.indices or batch.outputs or batch.started)
            and len(batch.outputs) < len(batch.items)
        ):
            return None
        if batch.answers and (
            not self._inbox.redirects()
            or control == "pause"
            or any(p.wait.kind == "external" for p in batch.answers.values())
        ):
            return None
        if terminal != "unknown" or policy.plan:
            await self._replay(batch.reply, batch.outputs, log.pending, policy, trace)
            self.settled_tools |= successes
        log.batch = None
        if terminal or self._inbox.control() == "cancel":
            raise StopRun(terminal or "cancelled")
        return None

    async def _finish(
        self, log: Transcript, trace: Trace, decision: Decision | None
    ) -> None:
        session, inbox = self.session, self._inbox
        reason = self.result.reason if self.result else "interrupted"
        try:
            saved = None
            if session.checkpoint:
                saved = session._seal(
                    elapsed=perf_counter() - log.started,
                    corrected=inbox.correcting(),
                    interrupted=reason in {"failed", "timeout", "cancelled"},
                )
            elif log.previous or log.writes:
                revoked = not self._live()
                if revoked or (
                    reason != "stop" and (decision or reason != "stopped" or log.batch)
                ):
                    session._park(self._snapshot(log, trace), revoked=revoked)
                    saved = session.checkpoint
            if (
                self.persist is not None
                and saved
                and trace.phase != "persist"
                and not saved.reconciliation_only
                and not session.uncertain
            ):
                self._save(saved, trace)
                if not self._live():
                    reason = "revoked"
                    self.result = log.result(trace, reason)
        except Exception as error:
            if trace.phase == "persist":
                await trace.emit("persist_failed", retain=True)
            if isinstance(error.__context__, asyncio.CancelledError):
                raise error.__context__ from error
            raise
        finally:
            session._release(self)
            state = session.checkpoint
            inbox.finish(reason, state is not None and not state.reconciliation_only)
            self._context_rows = ()
            self._contract = None
            self._selection.sources.clear()
            if self._children:
                for child in self._children.values():
                    child._abort()
                await cancel_and_join((), pending=self._children)
            trace.stage(trace.phase)
            await trace.emit("end", status=reason)


@dataclass(slots=True)
class Transcript:
    """Uncommitted rows and the operation evidence needed to pair them on interruption."""

    previous: Checkpoint | None
    pending: list[Message] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    writes: list[WriteReceipt] = field(default_factory=list)
    batch: Batch | None = None
    started: float = field(default_factory=lambda: perf_counter())

    def __post_init__(self) -> None:
        if self.previous:
            self.started -= self.previous.elapsed
            self.seen.update(self.previous.seen)
            self.writes.extend(self.previous.writes)

    def history(self, committed: list[Message]) -> tuple[tuple[Message, ...], int]:
        state = self.previous
        boundary = state.protected_from if state else len(committed)
        prefix = (self.batch.reply, self.batch.outputs) if self.batch else None
        history = paired_history(
            chain(state.history if state else committed, self.pending),
            boundary,
            self.writes,
            prefix,
        )
        return history, boundary

    def result(
        self,
        trace: Trace,
        reason: str,
        text: str = "",
        *,
        value: T | None = None,
        committed: bool = False,
        issue: tuple[str, str] | None = None,
        waiting: tuple[Pending, ...] = (),
        checks: tuple[CallCheck, ...] = (),
        planned: tuple[ToolCall, ...] = (),
    ) -> AgentResult[T]:
        return AgentResult(
            text=text,
            reason=reason,
            run_id=trace.run_id,
            task_id=trace.task_id,
            value=value,
            issue=issue,
            committed=committed,
            waiting=waiting,
            checks=checks,
            planned=planned,
            elapsed=perf_counter() - self.started,
            phase=trace.phase,
            writes=()
            if reason in {"revoked", "timeout", "failed", "cancelled"}
            else tuple(self.writes),
            **trace.usage.totals(),
        )

"""Exclusive turns, committed conversation history and tentative decisions."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from inspect import iscoroutine
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, overload
from uuid import uuid4

from .checkpoint import corrected as renew_approvals
from .checkpoint import decode_messages, encode_messages
from .context import _History, retain_history
from .engine import AgentResult
from .model import Message, committed_rows

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .agent import AgentRun
    from .budget import Budget
    from .checkpoint import Checkpoint, WriteReceipt
    from .definition import _Binding
    from .events import Receipt
    from .tools import Structured


T = TypeVar("T")
U = TypeVar("U")
D = TypeVar("D", bound="Decision")


@dataclass(slots=True)
class AgentSession(Generic[T]):
    messages: list[Message] = field(default_factory=list, repr=False)
    retain_continuations: bool = field(default=False, kw_only=True)
    checkpoint: Checkpoint | None = field(default=None, kw_only=True, repr=False)
    _decision: Decision | None = field(init=False, default=None, repr=False)
    _running: AgentRun | None = field(init=False, default=None, repr=False)
    epoch: object | None = field(init=False, default_factory=object, repr=False)
    scope: str | None = field(init=False, default=None, repr=False)

    history_chars: int | None = field(default=None, kw_only=True)
    _binding: _Binding[T] | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.history_chars is not None and (
            type(self.history_chars) is not int or self.history_chars < 1
        ):
            raise ValueError("Expected a positive history limit")
        if (
            self.messages
            and not self.retain_continuations
            and any(m.continuation is not None for m in self.messages)
        ):
            self.messages = committed_rows(self.messages)
        if self.history_chars and type(self.messages) is list:
            # A manually seeded transcript gets the same index as a bound session.
            seed, self.messages = self.messages, _History()
            if seed:
                self.messages.extend(seed)

    @classmethod
    def _bound(
        cls,
        binding: _Binding[T],
        scope: str,
        history_chars: int | None,
        checkpoint: Checkpoint | None,
        snapshot: dict[str, Any] | None,
    ) -> AgentSession[T]:
        window = binding.agent.window
        session = cls(
            _History(window.tool_chars) if window else [],
            history_chars=history_chars,
            checkpoint=checkpoint,
        )
        session.scope = scope
        session._binding = binding
        if snapshot is not None:
            if snapshot["guards"] != binding.guards():
                raise ValueError("Session guards changed")
            session._commit(decode_messages(snapshot["messages"]))
        return session

    def snapshot(self) -> dict[str, Any]:
        """Export only this owner's committed data. Store a pending Checkpoint separately."""
        if self._decision and self._decision.draft is not None:
            raise RuntimeError("Decision still pending")
        if self._running or self.epoch is None:
            raise RuntimeError("Cannot snapshot an active or revoked session")
        binding = self.binding
        if not self.scope:
            raise ValueError("A recoverable conversation needs an owner scope")
        agent = binding.agent
        allowed, shared = binding.allowed_tools, binding.shared
        return {
            "format": 1,
            "scope": self.scope,
            "shared": shared.id if shared else "",
            "pending": self.checkpoint.id if self.checkpoint else "",
            "budget": asdict(agent.budget),
            "history_chars": self.history_chars,
            "guards": binding.guards(),
            "groups": sorted(binding.active_groups),
            "unrestricted": allowed is None,
            "tools": {
                t.spec.name: t.binding
                for t in agent.tools
                if allowed is None or t.spec.name in allowed
            },
            "messages": encode_messages(self.messages),
        }

    @property
    def binding(self) -> _Binding[T]:
        if self._binding is None:
            raise ValueError("Use agent.session() to bind an agent")
        return self._binding

    @overload
    def turn(
        self,
        *,
        output: Structured[U] | type[U],
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
    ) -> AgentRun[U]: ...

    @overload
    def turn(
        self,
        *,
        output: None = None,
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
    ) -> AgentRun[T]: ...

    def turn(
        self,
        *,
        output: Structured[Any] | type[Any] | None = None,
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
    ) -> AgentRun[Any]:
        """Create one addressable run. Additional limits only narrow its grant."""
        return self.binding.turn(self, output, context, budget, allowed_tools)

    @overload
    async def run(
        self,
        message: Message | str | None = None,
        *,
        output: Structured[U] | type[U],
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
    ) -> AgentResult[U]: ...

    @overload
    async def run(
        self,
        message: Message | str | None = None,
        *,
        output: None = None,
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
    ) -> AgentResult[T]: ...

    async def run(
        self, message: Message | str | None = None, **options: Any
    ) -> AgentResult[Any]:
        return await self.turn(**options).run(message)

    async def resume(
        self,
        answers: dict[str, bool | str] | None = None,
        *,
        inference_only: bool = False,
    ) -> AgentResult[T]:
        return await self.turn().resume(answers, inference_only=inference_only)

    def validate(self, run: AgentRun) -> object | None:
        """Bind a run to this generation. None denotes a withdrawn grant."""
        if self._binding:
            self._binding.check(run)
        return self.epoch

    @property
    def busy(self) -> bool:
        """A team reservation excludes other work even before model admission."""
        return bool(self._running or self._decision)

    def owns(self, run: AgentRun) -> bool:
        return self._running is run

    def reserved(self, kind: type[D]) -> D | None:
        """Identify the active reservation without a second team registry."""
        return self._decision if isinstance(self._decision, kind) else None

    def available_to(self, run: AgentRun) -> bool:
        """Only the owner or an idle, authorized session can delegate."""
        return (
            self.epoch is not None
            and self.checkpoint is None
            and (
                self._running is run
                or (self._running is None and self._decision is None)
            )
        )

    def _claim(
        self,
        run: AgentRun,
        epoch: object | None,
        state: Checkpoint | None,
        decision: Decision | None,
    ) -> None:
        """Atomically bind a single turn after all caller configuration is final."""
        if self.validate(run) is not epoch or epoch is None:
            raise ValueError("Session cleared or revoked")
        if self._running or self._decision is not decision:
            raise RuntimeError("Run consumed or session busy")
        if self.uncertain:
            raise RuntimeError(
                "Verify the previous write and reconcile its operation ID"
            )
        if self.checkpoint is not state:
            raise RuntimeError("Resume or clear the pending session first")
        if self.scope is not None and run.scope != self.scope:
            raise ValueError("Session scope changed")
        if state is not None:
            state._consume()
            self.checkpoint = None
        if not run.dry_run:
            self.scope = run.scope
        self._running = run

    def _release(self, run: AgentRun) -> None:
        if self._running is not run:
            raise RuntimeError("Session ownership changed")
        self._running = None

    def _park(self, state: Checkpoint, *, revoked: bool = False) -> None:
        """An active turn owns the tool grant, including on an unbound session."""
        if not revoked:
            self.checkpoint = state
            return
        writes = (
            self._running._write_names()
            if self._running
            else frozenset(t.spec.name for t in self.binding.agent.tools if t.writes)
        )
        self.checkpoint = state._detach(writes)

    def _seal(self, reason: str, *, corrected: bool, elapsed: float) -> bool:
        """Include time spent saving and replace approvals corrected during that save."""
        state = self.checkpoint
        if not state or state.reconciliation_only:
            return False
        waiting = renew_approvals(state.waiting) if corrected else state.waiting
        changed = waiting is not state.waiting
        renew = changed or reason in {"failed", "timeout", "cancelled"}
        if renew or (
            state.budget.seconds is not None and reason in {"paused", "waiting"}
        ):
            state._consume()
            self.checkpoint = replace(
                state,
                waiting=waiting,
                id=uuid4().hex if renew else state.id,
                elapsed=elapsed,
            )
        return changed

    def _publish(
        self, pending: list[Message], final: Message, state: Checkpoint | None
    ) -> None:
        """Append a complete turn, or leave the reserved decision to its owner."""
        if self._decision:
            self._decision.draft = [*pending, final]
        elif state:
            self._commit([*state.history, *pending, final], reset=True)
        else:
            self._commit([*pending, final])

    def _commit(self, pending: list[Message], *, reset: bool = False) -> None:
        """Append settled rows, or replace the transcript after checkpoint replay."""
        if isinstance(self.messages, _History):
            self.messages.commit(
                pending,
                self.history_chars,
                reset,
                retain_continuations=self.retain_continuations,
            )
            return
        rows = pending if self.retain_continuations else committed_rows(pending)
        if self.history_chars:
            combined = rows if reset else [*self.messages, *rows]
            self.messages[:] = retain_history(combined, self.history_chars)
        else:
            self.messages[0 if reset else len(self.messages) :] = rows

    @property
    def recovery(
        self,
    ) -> Literal["busy", "none", "resume", "redeliver", "reconcile", "discard"]:
        """The current session action. A checkpoint never grants permission by itself."""
        if self.busy:
            return "busy"
        if not self.checkpoint:
            return "none"
        if self.uncertain:
            return "reconcile"
        if self.checkpoint.reconciliation_only:
            return "discard"
        if any(p.redeliver for p in self.checkpoint.waiting):
            return "redeliver"
        return "resume"

    @property
    def uncertain(self) -> WriteReceipt | None:
        """The operation to verify. Its id, not call.id, belongs to the destination."""
        if self.checkpoint and self.checkpoint.writes:
            last = self.checkpoint.writes[-1]
            if last.status == "unknown":
                return last
        return None

    def reconcile(
        self,
        operation_id: str,
        *,
        outcome: Literal["success", "not_executed", "unknown"],
    ) -> None:
        """Reconcile a destination-verified operation. Call IDs only pair messages."""
        state, receipt = self.checkpoint, self.uncertain
        if self.busy or not state or not receipt or receipt.id != operation_id:
            raise ValueError("No matching uncertain operation")
        if outcome != "unknown":
            self.checkpoint = state.resolved(outcome)

    def discard(self) -> None:
        """Explicitly abandon a known task, keeping committed conversation turns."""
        if self.busy or self.uncertain:
            raise RuntimeError("Task is active or requires reconciliation")
        if self.checkpoint:
            self.checkpoint._consume()
            self.checkpoint = None

    def _invalidate(self, *, clearing: bool = False) -> None:
        self._decision = None
        if self.checkpoint:
            self._park(self.checkpoint, revoked=True)
        self.epoch = None if self.messages and not clearing else object()
        self.messages.clear()

    def clear(self) -> None:
        if self.uncertain:
            raise RuntimeError("Reconcile the previous write before clearing")
        if not self.busy:
            self.discard()
        self._invalidate(clearing=True)
        if self._binding is None:
            self.scope = None
        if self._running:
            self._running._interrupt()

    def _revoke_member(self) -> None:
        """Only Team.leave can withdraw a bound member between runs."""
        if self.epoch is None:
            return
        if run := self._running:
            run.steer(kind="revoke", scope=run.scope)
            return
        worker = self._decision.worker if self._decision else None
        self._invalidate()
        if worker and worker is not asyncio.current_task():
            worker.cancel()

    def check_notice(self, text: str) -> None:
        if self.checkpoint or (self._decision and self._decision.draft):
            raise RuntimeError("Recipient waiting")
        if run := self._running:
            run._check_steer(text, "note", run.scope)
        elif self.history_chars and len(text) > self.history_chars:
            raise ValueError("Notice exceeds recipient history limit")

    def tell(self, message: Message) -> Receipt | None:
        if run := self._running:
            return run.steer(message.text, scope=run.scope)
        self._commit([message])
        return None

    def accept(
        self,
        key: U,
        result: AgentResult[T],
        notify: Callable[[U, AgentResult[T]], bool | None] | None = None,
    ) -> AgentResult[T]:
        """Temporarily expose the candidate to the host's synchronous transaction."""
        decision = self._decision
        assert decision and decision.draft
        draft, decision.draft = decision.draft, None
        previous = len(self.messages)
        # Only a bounded transcript can evict previous rows during an append.
        backup = (
            list(self.messages) if notify is not None and self.history_chars else None
        )
        state, self.checkpoint = self.checkpoint, None
        accepted = False
        try:
            self._commit(draft)
            ack = _notify(notify, key, result) if notify is not None else None
            accepted = ack is not False
            if ack is True and decision.valid and decision.run:
                decision.run._delivered()
            return (
                replace(result, committed=True)
                if accepted
                else withhold(result, "rejected")
            )
        finally:
            if not decision.valid:
                if state:
                    self._park(state, revoked=True)
            elif not accepted:
                if backup is not None:
                    self.messages[:] = backup
                elif isinstance(self.messages, _History):
                    self.messages.truncate(previous)
                else:
                    del self.messages[previous:]
                self.checkpoint = state
            elif state:
                state._consume()


@dataclass(slots=True)
class Decision(Generic[T]):
    """A seat's reservation is its identity from admission through acceptance."""

    session: AgentSession
    worker: asyncio.Task | None = None
    draft: list[Message] | None = field(default_factory=list)
    run: AgentRun[T] | None = None

    @property
    def valid(self) -> bool:
        return self.session._decision is self and self.session.epoch is not None

    async def current(self) -> bool:
        guard = self.session.binding.current
        if guard is None:
            return self.valid
        if not self.valid:
            return False
        if await guard() is True:
            return self.valid
        if self.valid:
            # This worker is already unwinding its own reservation.
            self.session._invalidate()
        return False

    def __enter__(self) -> Decision[T]:
        if self.session.recovery != "none":
            raise RuntimeError("Member busy or waiting")
        self.session._decision = self
        return self

    def __exit__(self, *exc: object) -> None:
        if self.session._decision is self:
            self.session._decision = None
        self.run = self.draft = None

    async def submit(
        self, run: AgentRun[T], message: str, deadline: float | None
    ) -> None:
        self.run = run
        await run._start(message, decision=self, team_deadline=deadline)

    def abort(self) -> None:
        if self.run is not None:
            self.run._abort()

    def finish(
        self,
        key: U,
        reason: str,
        notify: Callable[[U, AgentResult[T]], bool | None] | None,
    ) -> AgentResult[T]:
        # Even a timeout during the last guard retains the actual cost.
        try:
            result = self.run.result if self.run else None
            if result is None:
                result = AgentResult(reason=reason, phase="queue")
            elif reason:
                result = withhold(result, reason)
            if notify is None:
                return result
            if result.completed:
                return self.session.accept(key, result, notify)
            self.draft = None
            _notify(notify, key, result)
            return result
        finally:
            self.run = None


def _notify(
    notify: Callable[[U, AgentResult[T]], bool | None],
    key: U,
    result: AgentResult[T],
) -> bool | None:
    ack = notify(key, result)
    if iscoroutine(ack):
        ack.close()
    if ack is not None and type(ack) is not bool:
        raise TypeError("on_result must commit synchronously")
    return ack


def withhold(result: AgentResult[T], reason: str) -> AgentResult[T]:
    """Keep execution facts even if the decision is no longer publishable."""
    return replace(
        result,
        reason=reason,
        phase="authorization"
        if result.reason == "stop" and reason != "rejected"
        else result.phase,
        text="",
        issue=None,
        value=None,
        writes=(),
        waiting=(),
        planned=(),
        checks=(),
    )

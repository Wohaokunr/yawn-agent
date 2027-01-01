"""Exclusive turns, committed conversation history and tentative decisions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from inspect import iscoroutine
from typing import TYPE_CHECKING, Generic, Literal, TypeVar
from uuid import uuid4

from .checkpoint import corrected as renew_approvals
from .concurrency import Interrupt, by_deadline
from .context import _History, retain_history
from .engine import AgentResult
from .model import Message, committed_rows

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .agent import AgentRun
    from .checkpoint import Checkpoint, WriteReceipt
    from .definition import AgentSession
    from .integrations import Models


T = TypeVar("T")
U = TypeVar("U")


@dataclass(slots=True)
class SessionState:
    """Unbound transcript and exclusive task state for host-managed runs."""

    messages: list[Message] = field(default_factory=list, repr=False)
    retain_continuations: bool = field(default=False, kw_only=True)
    checkpoint: Checkpoint | None = field(default=None, kw_only=True, repr=False)
    _decision: Decision | None = field(init=False, default=None, repr=False)
    _running: AgentRun | None = field(init=False, default=None, repr=False)
    epoch: object | None = field(init=False, default_factory=object, repr=False)
    _scope: str | None = field(init=False, default=None, repr=False)

    history_chars: int | None = field(default=None, kw_only=True)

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

    @property
    def scope(self) -> str | None:
        return self._scope

    def _validate(self, run: AgentRun) -> object | None:
        """Bind a run to this generation. None denotes a withdrawn grant."""
        if self.scope is not None and run.scope != self.scope:
            raise ValueError("Session scope changed")
        return self.epoch

    @property
    def busy(self) -> bool:
        """A team reservation excludes other work even before model admission."""
        return bool(self._running or self._decision)

    def _owns(self, run: AgentRun) -> bool:
        return self._running is run

    def _available_to(self, run: AgentRun) -> bool:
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
        if self._validate(run) is not epoch or epoch is None:
            raise ValueError("Session cleared or revoked")
        if self._running or self._decision is not decision:
            raise RuntimeError("Run consumed or session busy")
        if self.uncertain:
            raise RuntimeError(
                "Verify the previous write and reconcile its operation ID"
            )
        if self.checkpoint is not state:
            raise RuntimeError("Resume or clear the pending session first")
        if state is not None:
            state._consume()
            self.checkpoint = None
        if not run.dry_run and self.scope is None:
            self._scope = run.scope
        self._running = run

    def _release(self, run: AgentRun) -> None:
        if self._running is not run:
            raise RuntimeError("Session ownership changed")
        self._running = None

    def _write_names(self) -> frozenset[str]:
        # An unbound state only needs to detach while its run still owns it.
        assert self._running is not None
        return self._running._write_names()

    def _park(self, state: Checkpoint, *, revoked: bool = False) -> None:
        self.checkpoint = state._detach(self._write_names()) if revoked else state

    def _seal(
        self,
        *,
        elapsed: float,
        corrected: bool,
        interrupted: bool = False,
        handoff: bool = False,
    ) -> Checkpoint | None:
        """Return only the version that the current owner must publish."""
        state = self.checkpoint
        if not state or state.reconciliation_only:
            return None
        waiting = renew_approvals(state.waiting) if corrected else state.waiting
        renew = interrupted or waiting is not state.waiting
        if not renew and not (handoff and state.budget.seconds is not None):
            return None
        state._consume()
        self.checkpoint = replace(
            state,
            waiting=waiting,
            id=uuid4().hex if renew else state.id,
            elapsed=elapsed,
        )
        return self.checkpoint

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
    ) -> Literal[
        "busy", "none", "resume", "redeliver", "reconcile", "discard", "clear"
    ]:
        """The current session action. A checkpoint never grants permission by itself."""
        if self.busy:
            return "busy"
        if not self.checkpoint:
            return "clear" if self.epoch is None else "none"
        if self.uncertain:
            return "reconcile"
        if self.checkpoint._spent or self.checkpoint.reconciliation_only:
            return "discard"
        if any(p.redeliver for p in self.checkpoint.waiting):
            return "redeliver"
        return "resume"

    @property
    def uncertain(self) -> WriteReceipt | None:
        """The operation to verify. Its id, not call.id, belongs to the destination."""
        if self.checkpoint and not self.checkpoint._spent and self.checkpoint.writes:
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
            self.checkpoint = state._resolved(outcome)

    def discard(self) -> None:
        """Explicitly abandon a known task, keeping committed conversation turns."""
        if self.busy or self.uncertain:
            raise RuntimeError("Task is active or requires reconciliation")
        if self.checkpoint and not self.checkpoint._spent:
            self.checkpoint._consume()
        self.checkpoint = None

    def _withdraw(self) -> None:
        """A withdrawn conversation with private history requires explicit clear()."""
        if self.epoch is not None:
            self._invalidate(None if self.messages else object())

    def _invalidate(self, epoch: object | None) -> None:
        """Fence the old generation before waking a queued or running worker."""
        decision, self._decision = self._decision, None
        if self.checkpoint:
            self._park(self.checkpoint, revoked=True)
        self.epoch = epoch
        self.messages.clear()
        if self._running:
            self._running._interrupt()
        elif decision:
            decision.interrupt()

    def clear(self) -> None:
        if self.uncertain:
            raise RuntimeError("Reconcile the previous write before clearing")
        if not self.busy:
            self.discard()
        self._invalidate(object())
        self._scope = None

    def _accept(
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
class Decision(Interrupt, Generic[T]):
    """A seat's reservation is its identity from admission through acceptance."""

    session: AgentSession
    message: str = field(repr=False)
    draft: list[Message] | None = field(default_factory=list)
    run: AgentRun[T] | None = None
    failures: set[str] | None = field(default=None, init=False, repr=False)

    @property
    def valid(self) -> bool:
        return self.session._decision is self and self.session.epoch is not None

    async def current(self) -> bool:
        guard = self.session._grant.current
        if guard is None:
            return self.valid
        if not self.valid:
            return False
        if await guard() is True:
            return self.valid
        if self.valid:
            # This worker is already unwinding its own reservation.
            self.session._withdraw()
        return False

    def __enter__(self) -> Decision[T]:
        if self.session.busy or self.session.checkpoint:
            raise RuntimeError("Member busy or waiting")
        self.session._decision = self
        return self

    def __exit__(self, *exc: object) -> None:
        if self.session._decision is self:
            self.session._decision = None
        self.run = self.draft = None

    async def wait(self, work: Awaitable[str], deadline: float | None) -> str:
        """Own the interruptible worker until its work and cleanup have finished."""
        try:
            reason = await by_deadline(work, deadline, control=self)
        except asyncio.TimeoutError:
            reason = "timeout"
        except asyncio.CancelledError:
            if self.valid:
                raise
            reason = "revoked"
        finally:
            self.worker = None
        return reason if self.valid else "revoked"

    async def submit(
        self, run: AgentRun[T], deadline: float | None, models: Models
    ) -> None:
        self.run = run
        await run._start(
            self.message, decision=self, team_deadline=deadline, models=models
        )

    def interrupt(self) -> None:
        if self.run is not None and self.session._owns(self.run):
            self.run._abort()
        elif self.worker is not None and self.worker is asyncio.current_task():
            # A limits callback can remove its own seat just before slot() waits.
            # Interrupt only if that reservation is still blocked on the next tick.
            asyncio.get_running_loop().call_soon(Interrupt.interrupt, self)
        else:
            Interrupt.interrupt(self)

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
                return self.session._accept(key, result, notify)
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

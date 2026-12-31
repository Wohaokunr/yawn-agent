"""Exclusive turns, committed conversation history and tentative decisions."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from inspect import iscoroutine
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, overload

from .budget import Budget
from .checkpoint import _encode, _messages
from .context import _History, retain_history
from .engine import AgentResult
from .model import Message, committed_rows

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .agent import AgentRun
    from .checkpoint import Checkpoint, WriteReceipt
    from .definition import _Binding
    from .events import Receipt
    from .tools import Structured


T = TypeVar("T")
U = TypeVar("U")


@dataclass(slots=True)
class AgentSession(Generic[T]):
    messages: list[Message] = field(default_factory=list, repr=False)
    retain_continuations: bool = field(default=False, kw_only=True)
    checkpoint: Checkpoint | None = field(default=None, kw_only=True, repr=False)
    _decision: Decision | None = field(init=False, default=None, repr=False)
    _running: AgentRun | None = field(init=False, default=None, repr=False)
    _epoch: int = field(init=False, default=0, repr=False)
    _scope: str | None = field(init=False, default=None, repr=False)
    _revoked: bool = field(init=False, default=False, repr=False)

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
        session = cls(history_chars=history_chars, checkpoint=checkpoint)
        session._scope = scope
        session._binding = binding
        if binding.agent.window and history_chars is None:
            session.messages = _History()
        if snapshot is not None:
            session._commit(list(_messages(snapshot["messages"])))
        return session

    def snapshot(self) -> dict[str, Any]:
        """Export only this owner's committed data. Store a pending Checkpoint separately."""
        if self._decision and self._decision.pending:
            raise RuntimeError("Decision still pending")
        if self._running or self._revoked:
            raise RuntimeError("Cannot snapshot an active or revoked session")
        binding = self._binding
        if not binding or not self._scope:
            raise ValueError("A recoverable conversation needs an owner scope")
        agent = binding.agent
        allowed, shared = binding.allowed_tools, binding.shared
        return {
            "format": 1,
            "scope": self._scope,
            "shared": shared.id if shared else "",
            "pending": self.checkpoint.id if self.checkpoint else "",
            "budget": asdict(agent.budget),
            "history_chars": self.history_chars,
            "guards": [
                getattr(binding, name) is not None
                for name in ("current", "permit", "review", "persist")
            ],
            "groups": sorted(binding.active_groups),
            "unrestricted": allowed is None,
            "tools": {
                t.spec.name: t._binding
                for t in agent.tools
                if allowed is None or t.spec.name in allowed
            },
            "messages": [
                {
                    "role": m.role,
                    "text": m.text,
                    "call_id": m.call_id,
                    "media": [_encode(part) for part in m.media],
                    "calls": [_encode(call) for call in m.calls],
                }
                for m in self.messages
            ],
        }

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
        if self._binding is None:
            raise ValueError("Use agent.session() to bind an agent")
        return self._binding.turn(self, output, context, budget, allowed_tools)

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

    def _available_to(self, run: AgentRun) -> bool:
        """Only the owner or an idle, authorized session can delegate."""
        return (
            not self._revoked
            and self.checkpoint is None
            and (
                self._running is run
                or (self._running is None and self._decision is None)
            )
        )

    def _claim(
        self,
        run: AgentRun,
        epoch: int,
        state: Checkpoint | None,
        decision: Decision | None,
    ) -> None:
        """Atomically bind a single turn after all caller configuration is final."""
        if self._binding:
            self._binding.check(run)
        if self._running or self._decision is not decision:
            raise RuntimeError("Run consumed or session busy")
        if self.uncertain:
            raise RuntimeError(
                "Verify the previous write and reconcile its operation ID"
            )
        if self.checkpoint is not state:
            raise RuntimeError("Resume or clear the pending session first")
        if epoch != self._epoch or self._revoked:
            raise ValueError("Session cleared or revoked")
        if self._scope is not None and run.scope != self._scope:
            raise ValueError("Session scope changed")
        if state is not None:
            state._consume()
            self.checkpoint = None
        if not run.dry_run:
            self._scope = run.scope
        self._running = run

    def _release(self, run: AgentRun) -> None:
        if self._running is not run:
            raise RuntimeError("Session ownership changed")
        self._running = None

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
        if self._running or self._decision:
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
        state = self.checkpoint
        if (
            self._running
            or self._decision
            or not state
            or not self.uncertain
            or state.writes[-1].id != operation_id
        ):
            raise ValueError("No matching uncertain operation")
        if outcome != "unknown":
            self.checkpoint = state.resolved(outcome)

    def discard(self) -> None:
        """Explicitly abandon a known task, keeping committed conversation turns."""
        if self._running or self._decision or self.uncertain:
            raise RuntimeError("Task is active or requires reconciliation")
        if self.checkpoint:
            self.checkpoint._consume()
            self.checkpoint = None

    def _invalidate(self) -> None:
        self._decision = None
        self._epoch += 1
        state, self.checkpoint = self.checkpoint, None
        if state and not state._spent:
            tools = self._binding.agent.tools if self._binding else ()
            detached = state._detach(frozenset(t.spec.name for t in tools if t.writes))
            if detached.writes:
                self.checkpoint = detached
        self._revoked = bool(self.messages)
        self.messages.clear()

    def clear(self) -> None:
        if self.uncertain:
            raise RuntimeError("Reconcile the previous write before clearing")
        if self._decision is None and self._running is None:
            self.discard()
        self._invalidate()
        if self._binding is None:
            self._scope = None
        self._revoked = False
        if self._running:
            self._running._interrupt()


@dataclass(slots=True)
class Decision(Generic[T]):
    """An identity captured before admission. Reserving it excludes every other turn."""

    session: AgentSession
    worker: asyncio.Task | None = None
    pending: bool = True
    draft: list[Message] | None = None
    run: AgentRun[T] | None = None
    _epoch: int = field(init=False)

    def __post_init__(self) -> None:
        self._epoch = self.session._epoch

    @property
    def valid(self) -> bool:
        return self.session._epoch == self._epoch and not self.session._revoked

    def __enter__(self) -> Decision[T]:
        if self.session.recovery != "none":
            raise RuntimeError("Member busy or waiting")
        self.session._decision = self
        return self

    def __exit__(self, *exc: object) -> None:
        if self.session._decision is self:
            self.session._decision = None
        self.run = self.draft = None

    @staticmethod
    def revoke(session: AgentSession) -> None:
        if run := session._running:
            run.steer(kind="revoke", scope=run.scope)
            return
        decision = session._decision
        session._invalidate()
        if (
            decision
            and decision.worker
            and decision.worker is not asyncio.current_task()
        ):
            decision.worker.cancel()

    def check_notice(self, text: str) -> None:
        if self.session.checkpoint or (
            self.session._decision and self.session._decision.draft is not None
        ):
            raise RuntimeError("Recipient waiting")
        if run := self.session._running:
            run._check_steer(text, "note", run.scope)
        elif self.session.history_chars and len(text) > self.session.history_chars:
            raise ValueError("Notice exceeds recipient history limit")

    def tell(self, message: Message) -> Receipt | None:
        if run := self.session._running:
            return run.steer(message.text, scope=run.scope)
        self.session._commit([message])
        return None

    async def submit(
        self,
        message: str,
        output: Structured[T] | type[T] | None,
        context: Sequence[Message],
        deadline: float | None,
    ) -> None:
        self.run = self.session.turn(output=output, context=context)
        await self.run._start(message, False, decision=self, team_deadline=deadline)

    def abort(self) -> None:
        if self.run is not None:
            self.run._cancel()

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
            return self.accept(key, result, notify) if notify is not None else result
        finally:
            self.run = None

    def accept(
        self,
        key: U,
        result: AgentResult[T],
        notify: Callable[[U, AgentResult[T]], bool | None] | None = None,
    ) -> AgentResult[T]:
        """Temporarily expose the candidate to the host's synchronous transaction."""
        session = self.session
        self.pending = False
        draft, self.draft = self.draft, None
        if not result.completed:
            if notify is not None:
                self._notify(notify, key, result)
            return result
        assert draft is not None
        previous = len(session.messages)
        # Only a bounded transcript can evict previous rows during an append.
        backup = (
            list(session.messages)
            if notify is not None and session.history_chars
            else None
        )
        state, session.checkpoint = session.checkpoint, None
        accepted = False
        try:
            session._commit(draft)
            ack = self._notify(notify, key, result) if notify is not None else None
            accepted = ack is not False
            if ack is True and self.valid and self.run:
                self.run._delivered()
            return (
                replace(result, committed=True)
                if accepted
                else withhold(result, "rejected")
            )
        finally:
            if not self.valid:
                if state:
                    session.checkpoint = state._detach()
            elif not accepted:
                if backup is not None:
                    session.messages[:] = backup
                elif isinstance(session.messages, _History):
                    session.messages.truncate(previous)
                else:
                    del session.messages[previous:]
                session.checkpoint = state
            elif state:
                state._consume()

    @staticmethod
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

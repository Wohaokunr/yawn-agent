"""Reusable definition, conversation ownership and explicit task recovery."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, overload

from .checkpoint import _encode, _messages
from .context import _History, retain_history
from .engine import minimum
from .budget import Budget
from .model import Message, committed_rows
from .tools import Structured

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from .agent import AgentRun
    from .budget import SharedBudget
    from .checkpoint import Checkpoint, Wait, WriteReceipt
    from .context import ContextWindow
    from .engine import AgentResult, AgentRound
    from .events import Event
    from .model import Model, ModelRequest, ToolCall, ToolSpec
    from .team import _Seat
    from .tools import Invocation, Tool, ToolOutput


T = TypeVar("T")
U = TypeVar("U")


@dataclass(frozen=True, slots=True)
class Agent(Generic[T]):
    model: Model
    tools: Sequence[Tool] = ()
    budget: Budget = field(default_factory=Budget)

    instructions: str = ""
    window: ContextWindow | None = None
    estimate_input: Callable[[ModelRequest], int] | None = None
    context: Callable[[AgentRound], Awaitable[tuple[Message, ...]]] | None = None
    project: Callable[[Invocation, ToolOutput], str | Awaitable[str]] | None = None

    output: Structured[T] | type[T] | None = None
    _prefix: tuple[Message, ...] = field(init=False, repr=False, compare=False)
    _specs: tuple[ToolSpec, ...] = field(init=False, repr=False, compare=False)
    _default_tools: dict[str, Tool] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", tuple(self.tools))
        object.__setattr__(
            self, "_default_tools", {t.spec.name: t for t in self.tools if not t.group}
        )
        object.__setattr__(
            self,
            "_prefix",
            (Message("system", self.instructions),) if self.instructions else (),
        )
        object.__setattr__(
            self, "_specs", tuple(t.spec for t in self._default_tools.values())
        )
        if isinstance(self.output, type):
            object.__setattr__(self, "output", Structured(self.output))
        if len({item.spec.name for item in self.tools}) != len(self.tools):
            raise ValueError("Duplicate tool definition")

    def session(
        self,
        *,
        scope: str = "",
        allowed_tools: frozenset[str] | None = None,
        active_groups: frozenset[str] = frozenset(),
        current: Callable[[], Awaitable[bool]] | None = None,
        permit: Callable[[ToolCall], Awaitable[bool]] | None = None,
        review: Callable[[Invocation], Wait | None] | None = None,
        shared: SharedBudget | None = None,
        persist: Callable[[Checkpoint], None] | None = None,
        on_event: Callable[[Event], None] | None = None,
        history_chars: int | None = None,
        checkpoint: Checkpoint | None = None,
        snapshot: dict[str, Any] | None = None,
    ) -> AgentSession[T]:
        """Bind the reusable definition and host checks once for a conversation."""
        from .agent import AgentRun

        agent = self
        if snapshot is not None:
            if (
                type(snapshot.get("format")) is not int
                or snapshot["format"] != 1
                or not scope
                or snapshot["scope"] != scope
                or snapshot["shared"] != (shared.id if shared else "")
                or snapshot["pending"] != (checkpoint.id if checkpoint else "")
                or snapshot["guards"]
                != [
                    current is not None,
                    permit is not None,
                    review is not None,
                    persist is not None,
                ]
            ):
                raise ValueError("Session owner, guards or pending task changed")
            grants = snapshot["tools"]
            allowed_tools = (
                frozenset(grants)
                if allowed_tools is None
                else allowed_tools.intersection(grants)
            )
            if any(
                t.spec.name in allowed_tools and grants[t.spec.name] != t._binding
                for t in self.tools
            ):
                raise ValueError("Session tool binding changed")
            if snapshot["unrestricted"] and allowed_tools == {
                t.spec.name for t in self.tools
            }:
                allowed_tools = None
            active_groups = active_groups.intersection(snapshot["groups"])
            history_chars = minimum(history_chars, snapshot["history_chars"])
            agent = replace(
                self, budget=self.budget.tightened(Budget._load(snapshot["budget"]))
            )
        session: AgentSession[T] = AgentSession(
            history_chars=history_chars, checkpoint=checkpoint
        )
        session._scope = scope
        session._factory = partial(
            AgentRun,
            agent,
            scope=scope,
            allowed_tools=frozenset(allowed_tools)
            if allowed_tools is not None
            else None,
            active_groups=frozenset(active_groups),
            current=current,
            permit=permit,
            review=review,
            shared=shared,
            persist=persist,
            on_event=on_event,
        )
        if agent.window and history_chars is None:
            session.messages = _History()
        if snapshot is not None:
            session._commit(list(_messages(snapshot["messages"])))
        return session


@dataclass(slots=True)
class AgentSession(Generic[T]):
    messages: list[Message] = field(default_factory=list, repr=False)
    retain_continuations: bool = field(default=False, kw_only=True)
    checkpoint: Checkpoint | None = field(default=None, kw_only=True, repr=False)
    _draft: list[Message] | None = field(init=False, default=None, repr=False)
    _seat: _Seat | None = field(init=False, default=None, repr=False)
    _running: AgentRun | None = field(init=False, default=None, repr=False)
    _epoch: int = field(init=False, default=0, repr=False)
    _scope: str | None = field(init=False, default=None, repr=False)
    _revoked: bool = field(init=False, default=False, repr=False)

    history_chars: int | None = field(default=None, kw_only=True)
    _factory: partial[AgentRun] | None = field(default=None, init=False, repr=False)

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

    def snapshot(self) -> dict[str, Any]:
        """Export only this owner's committed data. Store a pending Checkpoint separately."""
        if self._seat and self._seat.pending:
            raise RuntimeError("Decision still pending")
        if self._running or self._draft is not None or self._revoked:
            raise RuntimeError("Cannot snapshot an active or revoked session")
        factory = self._factory
        if not factory or not self._scope:
            raise ValueError("A recoverable conversation needs an owner scope")
        agent, options = factory.args[0], factory.keywords
        allowed, shared = options["allowed_tools"], options["shared"]
        return {
            "format": 1,
            "scope": self._scope,
            "shared": shared.id if shared else "",
            "pending": self.checkpoint.id if self.checkpoint else "",
            "budget": asdict(agent.budget),
            "history_chars": self.history_chars,
            "guards": [
                options[name] is not None
                for name in ("current", "permit", "review", "persist")
            ],
            "groups": sorted(options["active_groups"]),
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
        if self._factory is None:
            raise ValueError("Use agent.session() to bind an agent")
        run = self._factory(self)
        run._context_rows = tuple(context)
        if output is not None:
            run._contract = Structured(output) if isinstance(output, type) else output
        if budget is not None:
            run._budget = budget.tightened(run._budget)
        if allowed_tools is not None:
            names = frozenset(allowed_tools)
            run.allowed_tools = (
                names if run.allowed_tools is None else run.allowed_tools & names
            )
            run.activate(*run.active_groups)
        return run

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

    def _check_binding(self, run: AgentRun) -> None:
        # A manually constructed run may add guards, never drop the session grant.
        bound = self._factory
        if bound is not None:
            options = bound.keywords
            if run.agent is not bound.args[0] or run.shared is not options["shared"]:
                raise ValueError("Use the bound session's turn()")
            for name in ("current", "permit", "review", "persist"):
                if options[name] is not None and options[name] is not getattr(
                    run, name
                ):
                    raise ValueError(f"Cannot replace session {name}")
            ceiling = options["allowed_tools"]
            if ceiling is not None and (
                run.allowed_tools is None or not run.allowed_tools <= ceiling
            ):
                raise ValueError("Cannot expand session tools")

    def _claim(
        self, run: AgentRun, state: Checkpoint | None, seat: _Seat | None
    ) -> None:
        """Atomically bind a single turn after all caller configuration is final."""
        if (
            run._started
            or self._running
            or self._draft is not None
            or self._seat is not seat
        ):
            raise RuntimeError("Run consumed or session busy")
        self._check_binding(run)
        if (
            isinstance(run.agent, Agent)
            and run.allowed_tools is not None
            and not run._tools.keys() <= run.allowed_tools
        ):
            raise ValueError("Tool selection exceeds the current grant")
        if self.uncertain:
            raise RuntimeError(
                "Verify the previous write and reconcile its operation ID"
            )
        if self.checkpoint is not state:
            raise RuntimeError("Resume or clear the pending session first")
        if run._epoch != self._epoch or self._revoked:
            raise ValueError("Session cleared or revoked")
        if self._scope is not None and run.scope != self._scope:
            raise ValueError("Session scope changed")
        if state is not None:
            state._consume()
            self.checkpoint = None
        if not run.dry_run:
            self._scope = run.scope
        self._running = run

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
        if self._running or self._seat or self._draft is not None:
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
            or not state
            or not self.uncertain
            or state.writes[-1].id != operation_id
        ):
            raise ValueError("No matching uncertain operation")
        if outcome != "unknown":
            self.checkpoint = state.resolved(outcome)

    def discard(self) -> None:
        """Explicitly abandon a known task, keeping committed conversation turns."""
        if self._running or self._draft is not None or self.uncertain:
            raise RuntimeError("Task is active or requires reconciliation")
        if self.checkpoint:
            self.checkpoint._consume()
            self.checkpoint = None

    def _invalidate(self) -> None:
        self._seat = None
        self._draft = None
        self._epoch += 1
        state, self.checkpoint = self.checkpoint, None
        if state and not state._spent:
            tools = self._factory.args[0].tools if self._factory else ()
            detached = state._detach(frozenset(t.spec.name for t in tools if t.writes))
            if detached.writes:
                self.checkpoint = detached
        self._revoked = bool(self.messages)
        self.messages.clear()

    def clear(self) -> None:
        if self.uncertain:
            raise RuntimeError("Reconcile the previous write before clearing")
        if self._draft is None and self._running is None:
            self.discard()
        self._invalidate()
        if self._factory is None:
            self._scope = None
        self._revoked = False
        if self._running:
            self._running._interrupt()

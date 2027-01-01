"""Static agent definition and immutable session grants."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Generic, TypeVar, overload

from .agent import AgentRun
from .budget import Budget, Exhausted
from .checkpoint import (
    check_tool_binding,
    decode_messages,
    encode_messages,
    warn_local_tools,
)
from .context import _History
from .engine import minimum
from .integrations import check_model
from .model import Message, ModelRequest
from .session import Decision, SessionState
from .tools import Structured

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from .budget import SharedBudget
    from .checkpoint import Checkpoint, Wait
    from .context import ContextWindow
    from .engine import AgentResult, AgentRound
    from .events import Event, Receipt
    from .integrations import Route
    from .model import Model, ToolCall, ToolSpec
    from .tools import Invocation, Tool, ToolOutput

T = TypeVar("T")
U = TypeVar("U")
D = TypeVar("D", bound=Decision)


@dataclass(frozen=True, slots=True)
class Agent(Generic[T]):
    model: Model | Route | None = None
    tools: Sequence[Tool] = ()
    budget: Budget = field(default_factory=Budget)

    instructions: str = ""
    window: ContextWindow | None = None
    estimate_input: Callable[[ModelRequest], int] | None = None
    context: Callable[[AgentRound], Awaitable[tuple[Message, ...]]] | None = None
    project: Callable[[Invocation, ToolOutput], str | Awaitable[str]] | None = None

    output: Structured[T] | type[T] | None = None
    name: str = field(default="", kw_only=True)
    description: str = field(default="", kw_only=True)
    _prefix: tuple[Message, ...] = field(init=False, repr=False, compare=False)
    _specs: tuple[ToolSpec, ...] = field(init=False, repr=False, compare=False)
    _default_tools: dict[str, Tool] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        check_model(self.model)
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

    async def run(
        self,
        message: Message | str,
        *,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> AgentResult[T]:
        """Start one isolated task. Use session() for follow-ups or recovery."""
        if any(t.writes for t in self.tools):
            raise ValueError("Keep agent.session() to recover or reconcile writes")
        return await AgentRun(self, on_text=on_text).run(message)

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
        if self.model is None:
            raise ValueError("Provide a model on the agent or run it in a team")
        # Reconciliation and discard can consume a cursor before the first run.
        if checkpoint is not None and not checkpoint.reconciliation_only:
            checkpoint._check_owner(scope, shared)
        agent = self
        if snapshot is not None:
            if (
                type(snapshot.get("format")) is not int
                or snapshot["format"] != 1
                or not scope
                or snapshot["scope"] != scope
                or snapshot["shared"] != (shared.id if shared else "")
                or snapshot["pending"] != (checkpoint.id if checkpoint else "")
            ):
                raise ValueError("Session owner, guards or pending task changed")
            grants = snapshot["tools"]
            allowed_tools = (
                frozenset(grants)
                if allowed_tools is None
                else allowed_tools.intersection(grants)
            )
            for item in self.tools:
                if item.spec.name in allowed_tools:
                    check_tool_binding(
                        item.spec.name, grants[item.spec.name], item.binding
                    )
            if snapshot["unrestricted"] and allowed_tools == {
                t.spec.name for t in self.tools
            }:
                allowed_tools = None
            active_groups = active_groups.intersection(snapshot["groups"])
            history_chars = minimum(history_chars, snapshot["history_chars"])
            agent = replace(
                self, budget=self.budget.tightened(Budget.load(snapshot["budget"]))
            )
        binding = _Binding(
            agent,
            scope,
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
        return AgentSession(binding, history_chars, checkpoint, snapshot)

    def _directory(
        self,
        groups: frozenset[str],
        names: frozenset[str],
        allowed: frozenset[str] | None,
    ) -> dict[str, Tool]:
        if not groups and not names and allowed is None:
            return self._default_tools
        return {
            t.spec.name: t
            for t in self.tools
            if (not t.group or t.group in groups or t.spec.name in names)
            and (allowed is None or t.spec.name in allowed)
        }

    def _request(
        self, step: AgentRound, messages: tuple[Message, ...], offered: dict[str, Tool]
    ) -> ModelRequest:
        request = ModelRequest(
            messages,
            self._specs
            if offered is self._default_tools
            else tuple(t.spec for t in offered.values()),
            step.remaining_tokens,
            step.on_text,
            step.current,
            step.max_output_tokens,
        )
        if self.estimate_input is not None and step.remaining_tokens is not None:
            estimate = self.estimate_input(request)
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


@dataclass(frozen=True, slots=True)
class _Binding(Generic[T]):
    """The session grant survives turns, but is never serialized with its callbacks."""

    agent: Agent[T]
    scope: str
    allowed_tools: frozenset[str] | None
    active_groups: frozenset[str]
    current: Callable[[], Awaitable[bool]] | None
    permit: Callable[[ToolCall], Awaitable[bool]] | None
    review: Callable[[Invocation], Wait | None] | None
    shared: SharedBudget | None
    persist: Callable[[Checkpoint], None] | None
    on_event: Callable[[Event], None] | None

    _checks = ("current", "permit", "review", "persist")

    def guards(self) -> list[bool]:
        return [getattr(self, name) is not None for name in self._checks]

    def check(self, run: AgentRun) -> None:
        if run.agent is not self.agent or run.usage.shared is not self.shared:
            raise ValueError("Use the bound session's turn()")
        for name in self._checks:
            guard = getattr(self, name)
            if guard is not None and guard is not getattr(run, name):
                raise ValueError(f"Cannot replace session {name}")
        if self.allowed_tools is not None and (
            run.allowed_tools is None or not run.allowed_tools <= self.allowed_tools
        ):
            raise ValueError("Cannot expand session tools")


class AgentSession(SessionState, Generic[T]):
    """An agent with its own conversation and maximum host grant. Use Agent.session()."""

    __slots__ = ("_grant",)

    def __init__(
        self,
        binding: _Binding[T],
        history_chars: int | None,
        checkpoint: Checkpoint | None,
        snapshot: dict[str, Any] | None,
    ) -> None:
        window = binding.agent.window
        super().__init__(
            _History(window.tool_chars) if window else [],
            history_chars=history_chars,
            checkpoint=checkpoint,
        )
        self._grant = binding
        if snapshot is not None:
            if snapshot["guards"] != binding.guards():
                raise ValueError("Session guards changed")
            self._commit(decode_messages(snapshot["messages"]))

    @property
    def scope(self) -> str:
        return self._grant.scope

    def _validate(self, run: AgentRun) -> object | None:
        self._grant.check(run)
        return super()._validate(run)

    def _write_names(self) -> frozenset[str]:
        return frozenset(t.spec.name for t in self._grant.agent.tools if t.writes)

    def _reserved(self, kind: type[D]) -> D | None:
        """Identify the active reservation without a second team registry."""
        return self._decision if isinstance(self._decision, kind) else None

    def _check_notice(self, text: str) -> None:
        if self.checkpoint or (self._decision and self._decision.draft):
            raise RuntimeError("Recipient waiting")
        if run := self._running:
            run._check_steer(text, "note", run.scope)
        elif self.history_chars and len(text) > self.history_chars:
            raise ValueError("Notice exceeds recipient history limit")

    def _tell(self, message: Message) -> Receipt | None:
        if run := self._running:
            return run.steer(message.text, scope=run.scope)
        self._commit([message])
        return None

    def snapshot(self) -> dict[str, Any]:
        """Export only this owner's committed data. Store a pending Checkpoint separately."""
        if self._decision and self._decision.draft is not None:
            raise RuntimeError("Decision still pending")
        if self._running or self.epoch is None:
            raise RuntimeError("Cannot snapshot an active or revoked session")
        binding = self._grant
        if self.checkpoint and self.checkpoint._spent:
            raise RuntimeError("Cannot snapshot a consumed checkpoint")
        if not self.scope:
            raise ValueError("A recoverable conversation needs an owner scope")
        agent = binding.agent
        allowed, shared = binding.allowed_tools, binding.shared
        tools = {
            t.spec.name: t.binding
            for t in agent.tools
            if allowed is None or t.spec.name in allowed
        }
        warn_local_tools(tools.items())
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
            "tools": tools,
            "messages": encode_messages(self.messages),
        }

    @overload
    def turn(
        self,
        *,
        output: Structured[U] | type[U],
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> AgentRun[U]: ...

    @overload
    def turn(
        self,
        *,
        output: None = None,
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> AgentRun[T]: ...

    def turn(
        self,
        *,
        output: Structured[Any] | type[Any] | None = None,
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> AgentRun[Any]:
        """Create one addressable run. Additional limits only narrow its grant."""
        grant = self._grant
        allowed = grant.allowed_tools
        if allowed_tools is not None:
            allowed = (
                frozenset(allowed_tools)
                if allowed is None
                else allowed.intersection(allowed_tools)
            )
        return AgentRun(
            grant.agent,
            self,
            scope=self.scope,
            allowed_tools=allowed,
            active_groups=grant.active_groups,
            current=grant.current,
            permit=grant.permit,
            review=grant.review,
            shared=grant.shared,
            persist=grant.persist,
            on_event=grant.on_event,
            on_text=on_text,
            _context_rows=tuple(context),
            _output=output,
            _limit=budget,
        )

    @overload
    async def run(
        self,
        message: Message | str | None = None,
        *,
        output: Structured[U] | type[U],
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
        on_text: Callable[[str], Awaitable[None]] | None = None,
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
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> AgentResult[T]: ...

    async def run(
        self,
        message: Message | str | None = None,
        *,
        output: Structured[Any] | type[Any] | None = None,
        context: Sequence[Message] = (),
        budget: Budget | None = None,
        allowed_tools: frozenset[str] | None = None,
        on_text: Callable[[str], Awaitable[None]] | None = None,
    ) -> AgentResult[Any]:
        return await self.turn(
            output=output,
            context=context,
            budget=budget,
            allowed_tools=allowed_tools,
            on_text=on_text,
        ).run(message)

    async def resume(
        self,
        answers: dict[str, bool | str] | None = None,
        *,
        inference_only: bool = False,
    ) -> AgentResult[T]:
        return await self.turn().resume(answers, inference_only=inference_only)

"""Static agent definition and immutable session grants."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from .agent import AgentRun
from .budget import Budget, Exhausted
from .engine import minimum
from .model import Message, ModelRequest
from .session import AgentSession
from .tools import Structured

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from .budget import SharedBudget
    from .checkpoint import Checkpoint, Wait
    from .context import ContextWindow
    from .engine import AgentResult, AgentRound
    from .events import Event
    from .model import Model, ToolCall, ToolSpec
    from .tools import Invocation, Tool, ToolOutput

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Agent(Generic[T]):
    model: Model | None = None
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
    peers: Sequence[str] | None = field(default=None, kw_only=True)
    _prefix: tuple[Message, ...] = field(init=False, repr=False, compare=False)
    _specs: tuple[ToolSpec, ...] = field(init=False, repr=False, compare=False)
    _default_tools: dict[str, Tool] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.peers is not None:
            if isinstance(self.peers, (str, bytes)):
                raise TypeError("Pass a sequence of peer names")
            object.__setattr__(self, "peers", tuple(dict.fromkeys(self.peers)))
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

    async def run(self, message: Message | str) -> AgentResult[T]:
        """Start one isolated task. Use session() for follow-ups or recovery."""
        if any(t.writes for t in self.tools):
            raise ValueError("Keep agent.session() to recover or reconcile writes")
        return await self.session().run(message)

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
            if any(
                t.spec.name in allowed_tools and grants[t.spec.name] != t.binding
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
                self, budget=self.budget.tightened(Budget.load(snapshot["budget"]))
            )
        binding = _Binding(
            agent,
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
        return AgentSession._bound(binding, scope, history_chars, checkpoint, snapshot)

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

    def turn(
        self,
        session: AgentSession[T],
        output: Structured[Any] | type[Any] | None,
        context: Sequence[Message],
        budget: Budget | None,
        names: frozenset[str] | None,
    ) -> AgentRun[Any]:
        allowed = self.allowed_tools
        if names is not None:
            allowed = (
                frozenset(names) if allowed is None else allowed.intersection(names)
            )
        return AgentRun(
            self.agent,
            session,
            scope=session.scope or "",
            allowed_tools=allowed,
            active_groups=self.active_groups,
            current=self.current,
            permit=self.permit,
            review=self.review,
            shared=self.shared,
            persist=self.persist,
            on_event=self.on_event,
            _context_rows=tuple(context),
            _output=output,
            _limit=budget,
        )

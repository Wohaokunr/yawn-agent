"""Reusable definition, conversation ownership and explicit task recovery."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from .context import retain_history
from .engine import Budget

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from .agent import AgentRun
    from .budget import SharedBudget
    from .checkpoint import Checkpoint, Wait
    from .context import ContextWindow
    from .engine import AgentResult, AgentRound
    from .events import Event
    from .model import Message, Model, ModelRequest, ToolCall
    from .tools import Invocation, Structured, Tool, ToolOutput


@dataclass(frozen=True, slots=True)
class Agent:
    model: Model
    tools: Sequence[Tool] = ()
    budget: Budget = field(default_factory=Budget)

    instructions: str = ""
    window: ContextWindow | None = None
    estimate_input: Callable[[ModelRequest], int] | None = None
    context: Callable[[AgentRound], Awaitable[tuple[Message, ...]]] | None = None
    project: Callable[[Invocation, ToolOutput], str] | None = None

    output: Structured[Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", tuple(self.tools))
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
    ) -> AgentSession:
        """Bind the reusable definition and host checks once for a conversation."""
        from .agent import AgentRun

        session = AgentSession(history_chars=history_chars, checkpoint=checkpoint)
        session._scope = scope
        session._factory = partial(
            AgentRun,
            self,
            scope=scope,
            allowed_tools=allowed_tools,
            active_groups=active_groups,
            current=current,
            permit=permit,
            review=review,
            shared=shared,
            persist=persist,
            on_event=on_event,
        )
        return session


@dataclass(slots=True)
class AgentSession:
    messages: list[Message] = field(default_factory=list, repr=False)
    retain_continuations: bool = field(default=False, kw_only=True)
    checkpoint: Checkpoint | None = field(default=None, kw_only=True, repr=False)
    _running: AgentRun | None = field(init=False, default=None, repr=False)
    _epoch: int = field(init=False, default=0, repr=False)
    _scope: str | None = field(init=False, default=None, repr=False)
    _revoked: bool = field(init=False, default=False, repr=False)

    history_chars: int | None = field(default=None, kw_only=True)
    _factory: Callable[[AgentSession], AgentRun] | None = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.history_chars is not None and (
            type(self.history_chars) is not int or self.history_chars < 1
        ):
            raise ValueError("Expected a positive history limit")

    def turn(self) -> AgentRun:
        """Create one addressable run for stream(), steer() or delegation."""
        if self._factory is None:
            raise ValueError("Use agent.session() to bind an agent")
        return self._factory(self)

    async def run(self, message: Message | str | None = None) -> AgentResult:
        return await self.turn().run(message)

    async def resume(
        self,
        answers: dict[str, bool | str] | None = None,
        *,
        inference_only: bool = False,
    ) -> AgentResult:
        return await self.turn().resume(answers, inference_only=inference_only)

    def _commit(self, pending: list[Message]) -> None:
        """Apply the host's retention policy only to completed turns."""
        try:
            kept = (
                retain_history(pending, self.history_chars)
                if self.history_chars
                else pending
            )
            if not self.retain_continuations:
                kept = [
                    replace(m, continuation=None) if m.continuation is not None else m
                    for m in kept
                ]
            self.messages[:] = kept
        except BaseException:
            pending.pop()  # Never replay an uncommitted final reply.
            raise

    @property
    def uncertain(self) -> ToolCall | None:
        if self.checkpoint and self.checkpoint.writes:
            last = self.checkpoint.writes[-1]
            if last.status == "unknown":
                return last.call
        return None

    def reconcile(
        self,
        call_id: str,
        *,
        outcome: Literal["success", "not_executed", "unknown"] | None = None,
    ) -> None:
        """Verify by operation id. The old call-id form closes the verified task."""
        state = self.checkpoint
        if self._running or not state or not self.uncertain:
            raise ValueError("No matching uncertain operation")
        if outcome is None and self.uncertain.id == call_id:
            state._consume()
            self.checkpoint = None
        elif outcome is None or state.writes[-1].id != call_id:
            raise ValueError("Mismatched operation")
        elif outcome != "unknown":
            self.checkpoint = state.resolved(outcome)

    def discard(self) -> None:
        """Explicitly abandon a known task, keeping committed conversation turns."""
        if self._running or self.uncertain:
            raise RuntimeError("Task is active or requires reconciliation")
        if self.checkpoint:
            self.checkpoint._consume()
            self.checkpoint = None

    def _invalidate(self) -> None:
        self._epoch += 1
        if self.checkpoint and not self.checkpoint._spent:
            self.checkpoint._consume()
        self.checkpoint = None
        self._revoked = bool(self.messages)

    def clear(self) -> None:
        self._invalidate()
        self._scope = None
        self._revoked = False
        if self._running:
            self._running._interrupt()
        self.messages.clear()

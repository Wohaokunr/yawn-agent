"""Batch preparation does not claim quota, ask for approval or execute tools."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .engine import AgentRound, Budget
from .tools import (
    CallCheck,
    InvalidToolCall,
    Invocation,
    ToolLimits,
    ToolOutput,
    accept_calls,
    parse_batch,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from collections.abc import Set as AbstractSet

    from .model import Reply, ToolCall

Batch = list[tuple[Invocation, ToolOutput | None]]


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolPlan:
    budget: Budget = field(default_factory=Budget)
    execute: Callable[[Invocation], Awaitable[ToolOutput]] | None = None
    replay: Callable[[Reply, tuple[str, ...]], None] | None = None
    preflight: Callable[[Invocation], bool | ToolOutput | dict[str, object]] | None = (
        None
    )
    repair: Callable[[ToolCall, str], str] | None = None
    after_batch: Callable[[], Awaitable[None]] | None = None
    final_tools: frozenset[str] = frozenset()
    control_tools: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "final_tools", frozenset(self.final_tools))
        object.__setattr__(self, "control_tools", frozenset(self.control_tools))
        if self.control_tools and self.repair is None:
            raise ValueError("Bind a repair response for calls beyond the budget")
        if (self.execute is None) != (self.replay is None):
            raise ValueError("Tool execution and replay must be bound together")
        if self.execute is not None and self.preflight is None:
            raise ValueError("Bind a preflight validator for executable tools")


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPlan(ToolPlan):
    """A prepared model context, e.g. a host-owned multimodal transcript.

    The model callback supplies one reply. The runtime owns validation, dispatch,
    authorization, budgets and correlation. Replay receives only settled calls.
    """

    complete: Callable[[AgentRound], Awaitable[Reply | None]]


def prepare(
    plan: ToolPlan,
    reply: Reply,
    step: AgentRound,
    seen: set[str],
    *,
    allowed: AbstractSet[str] | None,
    limits: ToolLimits,
    offset: int,
    preview: bool,
) -> tuple[tuple[CallCheck, ...], Batch, str]:
    calls = reply.tool_calls
    checks = [
        CallCheck(
            c,
            visible=isinstance(c.name, str) and c.name in allowed
            if allowed is not None
            else None,
        )
        for c in calls
    ]
    batch: list[tuple[Invocation, ToolOutput | None]] = []

    def reject(reason: str = "invalid_calls"):
        return (
            tuple(
                replace(c, reason="batch_rejected") if c.ready else c for c in checks
            ),
            batch,
            reason,
        )

    if not accept_calls(calls, seen, limits):
        issue = (
            "budget"
            if len(calls) > limits.calls
            or any(
                isinstance(c.arguments, str) and len(c.arguments) > limits.arguments
                for c in calls
            )
            else "invalid_calls"
        )
        checks = [replace(c, reason=issue) for c in checks]
        return reject(issue)
    if (
        step.remaining_calls is not None
        and len(calls) > step.remaining_calls
        and not plan.control_tools
    ):
        checks = [replace(c, reason="budget") for c in checks]
        return reject("budget")
    if any(c.visible is False for c in checks):
        for i, check in enumerate(checks):
            if check.visible is False:
                checks[i] = replace(check, reason="unavailable")
            else:
                checks[i] = replace(check, reason="batch_rejected")
        return reject()
    try:
        arguments = parse_batch(calls)
    except InvalidToolCall as exc:
        for i, check in enumerate(checks):
            checks[i] = replace(
                check, reason="invalid_args" if i == exc.index else "batch_rejected"
            )
        if preview or plan.repair is None:
            return reject()
        for i, check in enumerate(checks):
            item = Invocation(check.call, {}, step, i, offset + i + 1)
            batch.append(
                (
                    item,
                    ToolOutput(plan.repair(check.call, check.reason), status="invalid"),
                )
            )
        return tuple(checks), batch, ""

    invalid = False
    over = False
    rejected = False
    for i, (check, values) in enumerate(zip(checks, arguments, strict=True)):
        call = check.call
        item = Invocation(call, values, step, i, offset + i + 1, reply.content, values)
        decision = plan.preflight(item) if plan.preflight else None
        if isinstance(decision, dict):
            item = replace(item, arguments=decision)
            decision = True
        rejection = None
        if decision is True:
            checks[i] = replace(
                check, arguments=item.arguments, schema="valid", reason="ready"
            )
        elif isinstance(decision, ToolOutput):
            rejection = decision
            denied = decision.status != "invalid"
            checks[i] = replace(
                check,
                rejection=decision,
                permission="denied" if denied else "unchecked",
                schema="unchecked" if denied else "invalid",
                reason="denied" if denied else "invalid_args",
            )
            rejected = True
        elif decision is not None or not preview:
            checks[i] = replace(check, reason="invalid_args", schema="invalid")
            invalid = True
        if (
            step.remaining_calls is not None
            and i >= step.remaining_calls
            and call.name not in plan.control_tools
        ):
            checks[i] = replace(checks[i], reason="budget")
            if not plan.control_tools or preview:
                over = True
            elif rejection is None:
                assert plan.repair
                rejection = ToolOutput(plan.repair(call, "budget"), status="denied")
        batch.append((item, rejection))
    if over or invalid:
        return reject("budget" if over else "invalid_calls")
    return (
        tuple(checks),
        batch,
        "invalid_calls" if preview and rejected else "",
    )

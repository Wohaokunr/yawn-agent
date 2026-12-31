"""Batch preparation does not claim quota, ask for approval or execute tools."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from .budget import Budget
from .engine import AgentRound
from .tools import (
    CallCheck,
    InvalidToolCall,
    Invocation,
    ToolLimits,
    ToolOutput,
    accept_calls,
    call_key,
    parse_batch,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from collections.abc import Set as AbstractSet

    from .checkpoint import Pending
    from .model import Reply, ToolCall
    from .tools import Tool

Entries = list[tuple[Invocation, ToolOutput | None]]


@dataclass(slots=True)
class Batch:
    """One validated proposal. Outputs are the settled prefix in proposal order."""

    reply: Reply
    answers: dict[str, Pending]
    items: Entries = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)

    # Only live during a parallel group. Admission may skip earlier busy slots.
    started: set[str] | None = None

    def remaining(
        self, calls: int, *, claimed: tuple[Pending, ...] | None, project: bool
    ) -> tuple[tuple[ToolCall, ...], tuple[Pending, ...]]:
        operations = self.reply.tool_calls
        # Calls already charged include the current dispatch even if its
        # handler or projection failed before it could append a result.
        # A restored batch owns its answers even before preflight runs.
        if self.started is not None:
            operations = tuple(
                c for c in operations[len(self.outputs) :] if c.id not in self.started
            )
        elif self.items:
            offset = self.items[0][0].number - 1
            operations = operations[calls - offset :]
        waiting = []
        for call in operations:
            pending = self.answers.get(call.id)
            if pending is None:
                continue
            if pending.wait.kind == "external":
                # Never publish an operation without a shared quota claim.
                if claimed is not None and not any(p.id == pending.id for p in claimed):
                    continue
                # A raw answer may not be serialized before projection.
                if project and isinstance(pending.answer, str):
                    pending = replace(pending, answer=None, redeliver=True)
            waiting.append(pending)
        return operations, tuple(waiting)

    def settle(
        self,
        result: ToolOutput,
        streak: list[str],
        *,
        native: bool = False,
        reused: bool = False,
    ) -> str:
        """Account in proposal order, independent of handler completion order."""
        item, rejection = self.items[len(self.outputs)]
        content = result.content
        if result.retryable or (
            result.status == "success" and not reused and not rejection
        ):
            streak.clear()
        else:
            reason = "reused" if reused else result.status
            key = reason + call_key(item.call.name, item.arguments)
            if result.status == "invalid":
                key += item.call.arguments
            if not streak or key != streak[-1]:
                streak.clear()
            if len(streak) < 3:
                streak.append(key)
            if len(streak) == 2 and not native:
                content += "\nSame outcome twice. Change the arguments or finish."
        self.outputs.append(content)
        if not result.stop:
            return ""
        return (
            result.status
            if result.status in {"unknown", "cancelled", "interrupted"}
            else "stopped"
        )

    def parallel_end(self, tools: dict[str, Tool], width: int) -> int:
        start = end = len(self.outputs)
        while end < min(start + width, len(self.items)):
            entry, rejection = self.items[end]
            if rejection or not tools[entry.call.name].parallel_safe:
                break
            end += 1
        return end


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPlan:
    """Host-owned model context. Replay receives only settled calls."""

    complete: Callable[[AgentRound], Awaitable[Reply | None]]
    budget: Budget = field(default_factory=Budget)
    execute: Callable[[Invocation], Awaitable[ToolOutput]] | None = None
    replay: Callable[[Reply, tuple[str, ...]], Awaitable[int | None] | None] | None = (
        None
    )
    preflight: Callable[[Invocation], bool | ToolOutput | dict[str, object]] | None = (
        None
    )
    repair: Callable[[ToolCall, str], str] | None = None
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


def prepare(
    plan: RunPlan | None,
    reply: Reply,
    step: AgentRound,
    seen: set[str],
    *,
    allowed: AbstractSet[str] | None,
    tools: dict[str, Tool],
    limits: ToolLimits,
    offset: int,
    preview: bool,
) -> tuple[tuple[CallCheck, ...], Entries, str]:
    controls = plan.control_tools if plan else frozenset()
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
        and not controls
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
        if preview or plan is None or plan.repair is None:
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
        if plan is None:
            decision = tools[call.name].normalize(values)
        else:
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
            and call.name not in controls
        ):
            checks[i] = replace(checks[i], reason="budget")
            if not controls or preview:
                over = True
            elif rejection is None:
                assert plan and plan.repair
                rejection = ToolOutput(plan.repair(call, "budget"), status="denied")
        batch.append((item, rejection))
    if over or invalid:
        return reject("budget" if over else "invalid_calls")
    return (
        tuple(checks),
        batch,
        "invalid_calls" if preview and rejected else "",
    )

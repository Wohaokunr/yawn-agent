"""One ordered proposal, from preflight to settlement and recovery."""

from __future__ import annotations

import asyncio
import re
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from hashlib import sha256
from inspect import isawaitable
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from .budget import Budget, Exhausted
from .checkpoint import Pending, Wait, WriteReceipt
from .concurrency import run_concurrent
from .engine import AgentRound, Revoked
from .tools import (
    CallCheck,
    Invocation,
    OutputError,
    ToolContext,
    ToolLimits,
    ToolOutput,
    call_key,
    decode_arguments,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from collections.abc import Set as AbstractSet

    from .events import Inbox, Trace
    from .model import Reply, ToolCall
    from .tools import ReadCache, Tool

Entries = list[tuple[Invocation, ToolOutput | None]]


def completed(writes: list[WriteReceipt], key: str, step: int) -> bool:
    if key:
        for receipt in reversed(writes):
            if receipt.key == key and receipt.step < step:
                return receipt.status == "success"
    return False


def review_call(
    item: Invocation,
    definition: Tool | None,
    review: Callable[[Invocation], Wait | None] | None,
) -> tuple[Wait | None, str]:
    if not definition:
        return None, ""
    wait = None
    if review is not None or definition.confirm is not None:
        before = call_key(item.call.name, item.arguments)
        if definition.confirm is not None:
            wait = definition.confirm(item)
            if not isinstance(wait, Wait) or wait.kind != "confirm":
                raise ValueError("A write confirmation is required")
            if review is not None and review(item) not in (None, wait):
                raise ValueError("Conflicting approval policies")
        elif review is not None:
            wait = review(item)
        if before != call_key(item.call.name, item.arguments):
            raise Revoked
    if not definition.writes or (wait and wait.kind == "ask"):
        return wait, ""
    # Keep only a fingerprint of the settled operation, independent of model IDs.
    key = call_key(
        item.call.name,
        {
            "args": item.arguments,
            "kind": wait.kind if wait else "",
            "reference": wait.reference if wait else "",
        },
    )
    return wait, sha256(key.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(slots=True)
class Batch:
    """One validated proposal. Outputs are the settled prefix in proposal order."""

    reply: Reply
    tools: dict[str, Tool] = field(repr=False)
    # Restored calls retain their original positions even before revalidation.
    indices: tuple[int, ...] = field(default=(), kw_only=True)
    answers: dict[str, Pending] = field(default_factory=dict, kw_only=True)
    items: Entries = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)

    # Only live during a parallel group. Admission may skip earlier busy slots.
    started: set[str] | None = None

    async def prepare(
        self,
        policy: Policy,
        step: AgentRound,
        seen: set[str],
        trace: Trace,
        *,
        allowed: AbstractSet[str] | None,
        preview: bool,
    ) -> tuple[tuple[CallCheck, ...], str, int]:
        """Publish validation only after the entire proposal is bound."""
        trace.stage("preflight")
        step, limits = trace.usage.preflight(step, handed_off=bool(self.answers))
        checks, reason = self.bind(
            policy.plan,
            step,
            seen,
            allowed if policy.plan else self.tools.keys(),
            limits,
            trace.usage.calls,
            preview,
        )
        for check in checks:
            if check.reason in {"unavailable", "invalid_args"}:
                await trace.emit(
                    "denied" if check.reason == "unavailable" else "invalid",
                    call_id=check.call.id,
                    retain=True,
                )
            await trace.emit("validated", check.call, check.schema)
        serial = (
            self.answers
            or policy.guarded
            or policy.plan
            or policy.reads
            or policy.review is not None
            or policy.project is not None
        )
        return checks, reason, 1 if serial else limits.parallel

    def bind(
        self,
        plan: RunPlan | None,
        step: AgentRound,
        seen: set[str],
        allowed: AbstractSet[str] | None,
        limits: ToolLimits,
        offset: int,
        preview: bool,
    ) -> tuple[tuple[CallCheck, ...], str]:
        reply = self.reply
        calls = reply.tool_calls
        controls = plan.control_tools if plan else frozenset()
        capacity = len(calls) if step.remaining_calls is None else step.remaining_calls
        visible = [
            None if allowed is None else isinstance(c.name, str) and c.name in allowed
            for c in calls
        ]
        # A resumed suffix already owns its call IDs in the task transcript.
        issue = validate_calls(calls, set() if self.indices else seen, limits)
        if not issue and len(calls) > capacity and not controls:
            issue = "budget"
        if issue or False in visible:
            return tuple(
                CallCheck(
                    call,
                    visible=shown,
                    reason=issue
                    or ("unavailable" if shown is False else "batch_rejected"),
                )
                for call, shown in zip(calls, visible, strict=True)
            ), issue or "invalid_calls"

        # Decode the entire proposal before any host preflight sees a valid prefix.
        arguments = []
        for i, call in enumerate(calls):
            values = decode_arguments(call.arguments)
            if values is None:
                rejected = tuple(
                    CallCheck(
                        c,
                        visible=visible[j],
                        reason="invalid_args" if j == i else "batch_rejected",
                    )
                    for j, c in enumerate(calls)
                )
                if preview or plan is None or plan.repair is None:
                    return rejected, "invalid_calls"
                for j, check in enumerate(rejected):
                    item = Invocation(check.call, {}, step, j, offset + j + 1)
                    error = ToolOutput(
                        plan.repair(check.call, check.reason), status="invalid"
                    )
                    self.items.append((item, error))
                return rejected, ""
            arguments.append(values)

        checks = []
        rejected_preview = False
        for i, (call, values) in enumerate(zip(calls, arguments, strict=True)):
            # Native preflight sees the raw invocation. Library tools can normalize
            # before construction, so the ordinary path creates each value once.
            normalized = (
                self.tools[call.name].normalize(values) if plan is None else values
            )
            item = Invocation(
                call,
                values if normalized is False else normalized,
                step,
                self.indices[i] if self.indices else i,
                offset + i + 1,
                reply.content,
                values,
            )
            if plan is None:
                decision = normalized is not False
            else:
                decision = plan.preflight(item) if plan.preflight is not None else None
                if isinstance(decision, dict):
                    item = replace(item, arguments=decision)
                    decision = True
            rejection = None
            if decision is True:
                check = CallCheck(
                    call, item.arguments, visible[i], schema="valid", reason="ready"
                )
            elif isinstance(decision, ToolOutput):
                rejection = decision
                denied = decision.status != "invalid"
                check = CallCheck(
                    call,
                    visible=visible[i],
                    rejection=decision,
                    permission="denied" if denied else "unchecked",
                    schema="unchecked" if denied else "invalid",
                    reason="denied" if denied else "invalid_args",
                )
                rejected_preview = preview
            elif decision is None and preview:
                check = CallCheck(call, visible=visible[i])
            else:
                check = CallCheck(
                    call, visible=visible[i], reason="invalid_args", schema="invalid"
                )
                issue = issue or "invalid_calls"
            if i >= capacity and call.name not in controls:
                check = replace(check, reason="budget")
                if preview:
                    issue = "budget"
                elif rejection is None:
                    assert plan and plan.repair is not None
                    rejection = ToolOutput(plan.repair(call, "budget"), status="denied")
            checks.append(check)
            self.items.append((item, rejection))
        if issue:
            checks = [
                replace(c, reason="batch_rejected") if c.ready else c for c in checks
            ]
        return tuple(checks), issue or ("invalid_calls" if rejected_preview else "")

    def hold(
        self,
        item: Invocation,
        request: Wait,
        *,
        review: Callable[[Invocation], Wait | None] | None,
        writes: list[WriteReceipt],
        together: bool,
        project: bool,
    ) -> None:
        """Only coalesce requests whose approval needs no further live checks."""
        if item.call.id not in self.answers:
            self.answers[item.call.id] = Pending(item.call, request)
        if not together:
            return
        for later, _ in self.items[len(self.outputs) + 1 :]:
            if later.call.id in self.answers:
                continue
            needed, key = review_call(later, self.tools[later.call.name], review)
            if needed and not completed(writes, key, item.step.index):
                if needed.kind == "external" and project:
                    break
                self.answers[later.call.id] = Pending(later.call, needed)

    def remaining(
        self,
        calls: int,
        *,
        claimed: tuple[Pending, ...] | None,
        project: bool,
    ) -> tuple[tuple[ToolCall, ...], tuple[Pending, ...], tuple[int, ...]]:
        # The charged position can be ahead of replay during dispatch or projection.
        # Parallel readers may instead have started out of order.
        calls_in_batch = self.reply.tool_calls
        positions = self.indices or tuple(range(len(calls_in_batch)))
        if self.started is not None:
            pending_indices = [
                i
                for i in range(len(self.outputs), len(calls_in_batch))
                if calls_in_batch[i].id not in self.started
            ]
            operations = tuple(calls_in_batch[i] for i in pending_indices)
            indices = tuple(positions[i] for i in pending_indices)
        else:
            start = calls - self.items[0][0].number + 1 if self.items else 0
            operations = calls_in_batch[start:]
            indices = positions[start:]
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
        return operations, tuple(waiting), indices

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

    def parallel_end(self, width: int) -> int:
        start = end = len(self.outputs)
        while end < min(start + width, len(self.items)):
            entry, rejection = self.items[end]
            if rejection or not self.tools[entry.call.name].parallel_safe:
                break
            end += 1
        return end

    async def verify(
        self, item: Invocation, wait: Wait | None, key: str | None, policy: Policy
    ) -> None:
        decision, binding = review_call(
            item, self.tools.get(item.call.name), policy.review
        )
        await policy.authorize(item.call, dispatch=True)
        if decision != wait or (key is not None and key != binding):
            raise Revoked

    async def execute(
        self,
        policy: Policy,
        trace: Trace,
        streak: list[str],
        width: int,
        writes: list[WriteReceipt],
        save: Callable[[], None] | None,
    ) -> tuple[str, set[str]]:
        """Parallel reads and serial operations publish exactly one ordered prefix."""
        plan = policy.plan
        if plan and plan.execute is None:
            return "invalid_calls", set()
        usage = trace.usage
        successes: set[str] = set()
        terminal = ""
        while not terminal and len(self.outputs) < len(self.items):
            start = len(self.outputs)
            item, rejection = self.items[start]
            if (
                policy.inbox.redirects()
                or (len(streak) >= 3 and not item.step.final)
                or (item.index and policy.closed())
            ):
                break
            end = self.parallel_end(width) if width > 1 else start
            reused = usage.reused
            if end > start + 1:
                self.started = set()
                results = await run_concurrent(
                    self.dispatch(entry, policy, trace, writes, save)
                    for entry, _ in self.items[start:end]
                )
            elif rejection is not None:
                await trace.emit("denied", call_id=item.call.id, retain=True)
                results = [rejection]
            else:
                call = item.call
                trace.stage("authorization")
                await trace.emit("permission", call)
                if policy.permit is not None and await policy.permit(call) is not True:
                    await trace.emit("denied", call_id=call.id, retain=True)
                    await policy.authorize()
                    if call.id in self.answers:
                        raise Revoked
                    return "stopped", successes
                # A stop callback may revoke access. Conversely, a slow access
                # check may outlive the window for starting tools.
                closed = policy.current is not None and policy.closed()
                await policy.authorize()
                if closed or policy.inbox.redirects() or not policy.accepts(call):
                    break
                dispatched = usage.dispatched
                try:
                    single = await self.resolve(item, policy, trace, writes, save)
                except Exhausted as exc:
                    return exc.reason, successes
                if single is None or (
                    policy.inbox.redirects() and usage.calls < item.number
                ):
                    break
                if (
                    plan
                    and single.status == "success"
                    and usage.dispatched > dispatched
                ):
                    successes.add(call.name)
                results = [single]

            # A later parallel reader may have started while an earlier one was queued.
            # Only append the contiguous settled prefix. Parallel claims are already paid.
            for result in results:
                current = self.items[len(self.outputs)][0]
                if self.started is not None and current.call.id not in self.started:
                    break
                usage.position(current.number)
                reason = self.settle(
                    result,
                    streak,
                    native=plan is not None,
                    reused=usage.reused > reused,
                )
                terminal = terminal or reason
                answer = self.answers.pop(current.call.id, None)
                if answer and isinstance(answer.answer, str):
                    await trace.emit("tool_done", current.call, answer.wait.kind)
            else:
                self.started = None
            if rejection is None:
                await policy.authorize()
        return terminal, successes

    async def resolve(
        self,
        item: Invocation,
        policy: Policy,
        trace: Trace,
        writes: list[WriteReceipt],
        save: Callable[[], None] | None,
    ) -> ToolOutput | None:
        call = item.call
        tool = self.tools.get(call.name)
        if tool and tool._available is not None and not tool._available(trace.run_id):
            # A resumed suffix can contain work owned by a prior reservation.
            await trace.emit("denied", call, retain=True)
            return ToolOutput("This operation is no longer active.", status="denied")
        wait, key = review_call(item, tool, policy.review)
        approval = self.answers.get(call.id)
        policy.check()
        if approval and (approval.call != call or approval.wait != wait):
            raise Revoked
        if completed(writes, key, item.step.index):
            trace.usage.reuse()
            await trace.emit("reused", call, retain=True)
            return ToolOutput("Already completed in this run. No new write was made.")
        if wait is not None and (not approval or approval.answer is None):
            trace.usage.check(more=True)
            self.hold(
                item,
                wait,
                review=policy.review,
                writes=writes,
                together=not policy.guarded and trace.usage.shared is None,
                project=policy.project is not None,
            )
            return None
        if approval and approval.answer is False:
            await trace.emit("denied", call)
            return ToolOutput("Request declined.", status="denied")
        if approval and isinstance(approval.answer, str):
            await policy.authorize(call, dispatch=True)
            result = ToolOutput(approval.answer)
            if key:
                policy.selection.sources.clear()
                trace.usage.position(item.number)
                record(
                    writes,
                    replace(item, operation_id=approval.id),
                    key,
                    "success",
                    wait,
                    save,
                )
            if approval.wait.kind == "external":
                return await policy.projected(item, result, trace)
            return result
        return await self.dispatch(item, policy, trace, writes, save, key, wait)

    async def dispatch(
        self,
        item: Invocation,
        policy: Policy,
        trace: Trace,
        writes: list[WriteReceipt],
        save: Callable[[], None] | None,
        write_key: str = "",
        wait: Wait | None = None,
    ) -> ToolOutput:
        call = item.call
        tool = self.tools.get(call.name)
        slots = tool._slots if tool else None
        cache = policy.reads
        key = (
            cache.key(call.name, item.arguments)
            if cache and not (tool and tool.writes)
            else None
        )
        sources = policy.selection.sources
        if key is None:
            sources.clear()
        elif cache and (source := sources.get(key)):
            trace.usage.reuse()
            await trace.emit("reused", call, retain=True)
            return ToolOutput(cache.duplicate(source[1]))

        async with slots.slot(call.name) if slots else nullcontext():
            blocked = trace.queue is not None and trace.queue.full()
            await trace.emit("tool", call, retain=True)
            if (
                slots
                or blocked
                or trace.on_event is not None
                or wait
                or policy.review is not None
                or cache is not None
            ):
                await self.verify(item, wait, write_key, policy)
            else:
                policy.check()
            if policy.inbox.redirects():
                return SUPERSEDED
            plan = policy.plan
            trace.usage.claim(final=bool(plan and call.name in plan.final_tools))
            if self.started is not None:
                self.started.add(call.id)
            if write_key:
                item = replace(item, operation_id=uuid4().hex)
                if save:
                    try:
                        record(
                            writes,
                            item,
                            write_key,
                            "unknown",
                            wait,
                            save,
                            dispatched=False,
                        )
                    except BaseException:
                        writes[-1] = replace(writes[-1], status="not_executed")
                        raise
                    ready = False
                    try:
                        await self.verify(item, wait, write_key, policy)
                        if trace.usage.shared:
                            trace.usage.shared.check(needs_round=True)
                        ready = not policy.inbox.redirects()
                    finally:
                        if not ready:
                            record(
                                writes,
                                item,
                                write_key,
                                "not_executed",
                                wait,
                                save,
                                dispatched=False,
                            )
                    if not ready:
                        return SUPERSEDED
            trace.stage("execute")
            trace.usage.dispatch()
            try:
                if plan:
                    assert plan.execute is not None
                    result = await plan.execute(item)
                else:
                    assert tool
                    result = await invoke(tool, item, policy, trace)
            except OutputError:
                if write_key:
                    record(writes, item, write_key, "success", wait, save)
                await trace.emit("tool_done", call, "projection_failed")
                raise
            except BaseException as exc:
                status = (
                    "unknown"
                    if tool and tool.writes
                    else (
                        "cancelled"
                        if isinstance(exc, asyncio.CancelledError)
                        else "failed"
                    )
                )
                if write_key:
                    record(writes, item, write_key, "unknown", wait, save)
                await trace.emit("tool_done", call, status)
                if status == "unknown" and isinstance(
                    exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)
                ):
                    return ToolOutput(
                        "Verify the result before retrying.", status="unknown"
                    )
                raise
            if write_key and (result.status != "denied" or save):
                if result.status in ("cancelled", "interrupted"):
                    result = replace(result, status="unknown")
                record(
                    writes,
                    item,
                    write_key,
                    result.status
                    if result.status in ("success", "unknown")
                    else "not_executed",
                    wait,
                    save,
                )
            result = await policy.projected(item, result, trace)
            await trace.emit("tool_done", call, result.status)
            if key is not None and result.cacheable:
                sources[key] = (call.id, item.step.index + 1)
            return result


SUPERSEDED = ToolOutput("Superseded before dispatch.", status="denied")


def record(
    writes: list[WriteReceipt],
    item: Invocation,
    key: str,
    status: Literal["success", "unknown", "not_executed"],
    wait: Wait | None,
    save: Callable[[], None] | None,
    *,
    dispatched: bool = True,
) -> None:
    if writes and writes[-1].id == item.operation_id:
        writes[-1] = replace(writes[-1], status=status, dispatched=dispatched)
    else:
        writes.append(
            WriteReceipt(
                item.call,
                item.step.index,
                key,
                status,
                id=item.operation_id,
                index=item.index,
                number=item.number,
                reference=wait.reference if wait else "",
                dispatched=dispatched,
            )
        )
    if save:
        save()


async def invoke(
    tool: Tool, item: Invocation, policy: Policy, trace: Trace
) -> ToolOutput:
    args = item.arguments
    # Track only this assignment. A handler may mutate its inputs or receive
    # a private ToolContext, neither of which belongs to the operation identity.
    failures = policy.failures
    key = call_key(item.call.name, args) if failures is not None else ""
    if not tool.context:
        value = await tool.execute(args)
    else:
        # A retained ToolContext must stop authorizing and release all live bindings.
        reports = 0
        active: tuple[Policy, Trace, Invocation, Tool] | None = (
            policy,
            trace,
            item,
            tool,
        )

        async def report(done: int, total: int, stage: str) -> None:
            nonlocal reports
            if active is None or reports >= 32:
                return
            access, publisher, invocation, definition = active
            await access.authorize(None)
            if active is not None and not access.inbox.redirects():
                reports += 1
                await publisher.emit(
                    "progress",
                    invocation.call,
                    status=stage,
                    completed=done,
                    total=total,
                    cancellable=definition._slots is None,
                )

        async def current() -> bool:
            if active is None:
                return False
            access, _, invocation, _ = active
            try:
                await access.authorize(invocation.call, dispatch=True)
            except Revoked:
                return False
            return active is not None and not access.inbox.redirects()

        context = ToolContext(
            trace.task_id,
            trace.run_id,
            item.operation_id,
            current,
            _report=report,
            step=item.step.index,
            deadline=policy.deadline,
        )
        try:
            value = await tool.execute({**args, tool.context: context})
        finally:
            active = None
    result = value if isinstance(value, ToolOutput) else ToolOutput(value)
    if failures is not None:
        if result.status == "success":
            failures.discard(key)
        else:
            failures.add(key)
    return result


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


def validate_calls(
    calls: tuple[ToolCall, ...], seen: set[str], limits: ToolLimits
) -> str:
    """Reserve all correlation IDs together. Size errors take precedence."""
    if len(calls) > limits.calls:
        return "budget"
    ids: set[str] = set()
    for call in calls:
        if isinstance(call.arguments, str) and len(call.arguments) > limits.arguments:
            return "budget"
        if (
            isinstance(call.id, str)
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", call.id)
            and isinstance(call.name, str)
            and call.name.strip()
            and isinstance(call.arguments, str)
        ):
            ids.add(call.id)
    if len(ids) != len(calls) or not seen.isdisjoint(ids):
        return "invalid_calls"
    seen.update(ids)
    return ""


@dataclass(slots=True)
class Selection:
    """The active grant owns read references. Issued batches retain their offered directory."""

    groups: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()
    tools: dict[str, Tool] = field(default_factory=dict)
    sources: dict[str, tuple[str, int]] = field(default_factory=dict)

    def offer(self, run_id: str) -> dict[str, Tool]:
        """Keep the registered bindings, advertise only this execution's capabilities."""
        tools = self.tools
        for name, tool in self.tools.items():
            if tool._available is not None and not tool._available(run_id):
                if tools is self.tools:
                    tools = tools.copy()
                del tools[name]
        return tools

    def select(
        self, groups: frozenset[str], names: frozenset[str], tools: dict[str, Tool]
    ) -> None:
        self.groups, self.names, self.tools = groups, names, tools
        # In-flight reads keep their old directory, including during tool_done.
        self.sources = {}

    def forget(self, call_ids: set[str]) -> None:
        for key, source in tuple(self.sources.items()):
            if source[0] in call_ids:
                del self.sources[key]


@dataclass(slots=True)
class Policy:
    """Live checks shared by model admission, dispatch, approval and progress."""

    check: Callable[[], None]
    selection: Selection
    current: Callable[[], Awaitable[bool]] | None
    permit: Callable[[ToolCall], Awaitable[bool]] | None
    review: Callable[[Invocation], Wait | None] | None
    stop_tools: Callable[[], bool] | None
    deadline: float | None
    inbox: Inbox
    plan: RunPlan | None
    project: Callable[[Invocation, ToolOutput], str | Awaitable[str]] | None
    reads: ReadCache | None
    failures: set[str] | None

    @property
    def guarded(self) -> bool:
        return (
            self.permit is not None
            or self.current is not None
            or self.stop_tools is not None
        )

    def accepts(self, call: ToolCall) -> bool:
        """Consult the live directory and the host stop switch after any waits."""
        return not self.closed() and (
            self.plan is not None or call.name in self.selection.tools
        )

    def closed(self) -> bool:
        return self.stop_tools is not None and self.stop_tools()

    async def authorize(
        self, call: ToolCall | None = None, *, dispatch: bool = False
    ) -> None:
        if (
            call is not None
            and self.permit is not None
            and await self.permit(call) is not True
        ):
            raise Revoked
        if self.current is not None and await self.current() is not True:
            raise Revoked
        if dispatch and call is not None and not self.accepts(call):
            raise Revoked
        self.check()

    async def projected(
        self, item: Invocation, result: ToolOutput, trace: Trace
    ) -> ToolOutput:
        if self.project is None:
            return result
        trace.stage("project")
        await self.authorize()
        text = self.project(item, result)
        if isawaitable(text):
            text = await text
            await self.authorize()
        return replace(result, content=text)

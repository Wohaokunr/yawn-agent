"""Run-scoped observations and in-process steering receipts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import KW_ONLY, dataclass, field
from time import perf_counter
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from .concurrency import Interrupt
from .engine import Totals
from .model import Message

if TYPE_CHECKING:
    from collections.abc import Callable

    from .budget import _Usage
    from .model import ToolCall


@dataclass(frozen=True, slots=True)
class Event(Totals):
    kind: str
    step: int
    call_id: str = ""
    tool: str = ""
    run_id: str = ""
    parent_id: str = ""
    status: str = ""
    _: KW_ONLY
    text: str = field(default="", repr=False)
    task_id: str = ""
    completed: int | None = None
    total: int | None = None
    cancellable: bool | None = None
    phase: str = ""
    timings: tuple[tuple[str, float], ...] = ()
    member: str = ""
    target: str = ""
    team_id: str = ""


class EventQueue(asyncio.Queue[Event | None]):
    """Backpressure for data, with room for the bounded shutdown notifications."""

    finishing = False

    def full(self) -> bool:
        return not self.finishing and super().full()


async def receive(
    queue: asyncio.Queue[Event | None], task: asyncio.Task
) -> AsyncIterator[Event]:
    """The producer never needs to wait for a free slot to signal completion."""

    def wake(_: asyncio.Task) -> None:
        if queue.empty():
            queue.put_nowait(None)

    task.add_done_callback(wake)
    while not task.done() or not queue.empty():
        event = await queue.get()
        if event is None:
            break
        yield event
    await task


@dataclass(slots=True)
class Receipt:
    run_id: str
    id: str = field(default_factory=lambda: uuid4().hex, init=False)
    status: str = field(default="pending", init=False)
    delivered: bool = field(default=False, init=False)
    _done: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)

    async def wait(self) -> str:
        await self._done.wait()
        return self.status

    def _settle(self, status: str) -> None:
        self.status = status
        self._done.set()


InputKind = Literal["note", "correct", "member", "pause", "cancel", "revoke"]


@dataclass(frozen=True, slots=True)
class Input:
    kind: InputKind
    text: str = field(repr=False)
    receipt: Receipt

    def finish(self, reason: str, checkpointed: bool) -> None:
        if checkpointed and self.receipt.status == "in_context":
            self.receipt._settle("checkpointed")
            return
        expected = {"pause": "paused", "cancel": "cancelled", "revoke": "revoked"}.get(
            self.kind
        )
        self.receipt._settle("processed" if expected == reason else "unconsumed")


@dataclass(slots=True)
class Inbox(Interrupt):
    """Run-local interventions. Only receipts survive confirmed processing."""

    queued: list[Input] = field(default_factory=list)
    processed: list[Receipt] = field(default_factory=list)

    def put(
        self, run_id: str, kind: InputKind, text: str, *, interrupt: bool = False
    ) -> Receipt:
        # A callback on the worker itself could only request cancellation.
        # A later external signal must still interrupt, reusing the same receipt.
        if interrupt and kind in {"cancel", "revoke"}:
            self.interrupt()
        if kind in {"pause", "cancel", "revoke"}:
            for item in self.queued:
                if item.kind == kind:
                    return item.receipt
        receipt = Receipt(run_id)
        self.queued.append(Input(kind, text, receipt))
        return receipt

    def control(self) -> str:
        if not self.queued:
            return ""
        kinds = {i.kind for i in self.queued}
        return next((k for k in ("revoke", "cancel", "pause") if k in kinds), "")

    def redirects(self) -> bool:
        return bool(self.queued) and any(
            item.kind not in {"note", "member"} and item.receipt.status == "pending"
            for item in self.queued
        )

    def correcting(self) -> bool:
        return any(
            i.kind == "correct" and i.receipt.status == "pending" for i in self.queued
        )

    def inject(self, rows: list[Message]) -> int:
        for item in self.queued:
            if item.receipt.status == "pending":
                rows.append(
                    Message("assistant", "[member data] " + item.text)
                    if item.kind == "member"
                    else Message("user", item.text)
                )
                item.receipt.status = "in_context"
        return len(self.queued)

    def consume(self, count: int) -> None:
        for item in self.queued[:count]:
            item.receipt._settle("processed")
            self.processed.append(item.receipt)
        del self.queued[:count]

    def finish(self, reason: str, checkpointed: bool) -> None:
        self.worker = None
        for item in self.queued:
            item.finish(reason, checkpointed)
        self.queued.clear()
        if reason != "stop":
            self.processed.clear()


@dataclass(slots=True)
class Trace:
    """One event publisher. Streaming and synchronous observation share the same clock."""

    run_id: str
    task_id: str
    parent_id: str
    usage: _Usage
    audit: list[Event]
    on_event: Callable[[Event], None] | None
    queue: EventQueue | None
    step: int = 0
    phase: str = ""
    since: float = 0
    elapsed: dict[str, float] = field(default_factory=dict)

    @property
    def observed(self) -> bool:
        return self.on_event is not None or self.queue is not None

    def stage(self, phase: str) -> None:
        if self.on_event is None and self.queue is None:
            self.phase = phase
            return
        now = perf_counter()
        if self.phase:
            self.elapsed[self.phase] = (
                self.elapsed.get(self.phase, 0.0) + now - self.since
            )
        self.phase, self.since = phase, now

    async def emit(
        self,
        kind: str,
        call: ToolCall | None = None,
        status: str = "",
        *,
        retain: bool = False,
        call_id: str = "",
        completed: int | None = None,
        total: int | None = None,
        cancellable: bool | None = None,
    ) -> None:
        if not retain and self.on_event is None and self.queue is None:
            return
        event = Event(
            kind,
            self.step,
            call.id if call else call_id,
            call.name if call else "",
            status=status,
            completed=completed,
            total=total,
            cancellable=cancellable,
            run_id=self.run_id,
            phase=self.phase,
            timings=tuple(self.elapsed.items()) if kind == "end" else (),
            **self.usage.totals(),
            task_id=self.task_id,
            parent_id=self.parent_id,
        )
        # The compact audit list keeps its original contract. Deltas are transient.
        if retain:
            if len(self.audit) == 256:
                del self.audit[:64]
            self.audit.append(event)
        if self.queue is not None:
            # A parent may have to join this producer before its consumer resumes.
            if kind in {"cancelled", "revoked", "persist_failed", "failed", "end"}:
                self.queue.finishing = True
            await self.queue.put(event)
        if self.on_event is not None:
            with suppress(Exception, asyncio.CancelledError):
                self.on_event(event)

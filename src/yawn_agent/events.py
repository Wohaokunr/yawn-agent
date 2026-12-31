"""Run-scoped observations and in-process steering receipts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Literal
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    step: int
    call_id: str = ""
    tool: str = ""
    run_id: str = ""
    parent_id: str = ""
    status: str = ""
    tokens: int | None = None
    calls: int = 0
    text: str = field(default="", repr=False)
    task_id: str = ""
    completed: int | None = None
    total: int | None = None
    cancellable: bool | None = None
    phase: str = ""
    timings: tuple[tuple[str, float], ...] = ()
    attempts: int | None = None
    proposals: int = 0
    dispatched: int = 0
    reused: int = 0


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

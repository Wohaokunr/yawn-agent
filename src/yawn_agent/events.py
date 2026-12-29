"""Run-scoped observations and in-process steering receipts."""

from __future__ import annotations

import asyncio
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


@dataclass(slots=True)
class Receipt:
    run_id: str
    id: str = field(default_factory=lambda: uuid4().hex, init=False)
    status: str = field(default="pending", init=False)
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

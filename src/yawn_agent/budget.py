"""Optional task-wide accounting for related runs on the same event loop."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from time import monotonic
from typing import Any
from uuid import uuid4

from .engine import AgentRound, Budget, minimum
from .model import ModelError, Reply


class Exhausted(Exception):
    """No further business operation may be started."""


def accumulate(total: int | None, amount: int | None) -> int | None:
    if total is None or type(amount) is not int or amount < 0:
        return None
    return total + amount


@dataclass(slots=True)
class SharedBudget:
    """One live task account. A token cap serializes metering, never tool execution."""

    limit: Budget
    id: str = field(default_factory=lambda: uuid4().hex, init=False)
    rounds: int = field(default=0, init=False)
    calls: int = field(default=0, init=False)
    tokens: int | None = field(default=0, init=False)
    elapsed: float = field(default=0, init=False)
    _started: float = field(default=0, init=False, repr=False)
    _active: int = field(default=0, init=False, repr=False)
    _inflight: int = field(default=0, init=False, repr=False)
    _meter: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def snapshot(self) -> dict[str, Any]:
        """Capture a private account for a host-owned atomic transaction.

        An unfinished model request has unknown usage. Time-limited work
        requires a quiescent boundary to avoid forgiving in-flight time.
        """
        if self._active and self.limit.seconds is not None:
            raise RuntimeError("Wait for timed runs to settle")
        return {
            "format": 1,
            "id": self.id,
            "limit": asdict(self.limit),
            "rounds": self.rounds,
            "calls": self.calls,
            "tokens": None if self._inflight else self.tokens,
            "elapsed": self.elapsed
            + (monotonic() - self._started if self._active else 0),
        }

    @classmethod
    def restore(cls, data: dict[str, Any], *, limit: Budget) -> SharedBudget:
        """Rebind a trusted, exclusively claimed account under today's ceiling."""
        if (
            type(data.get("format")) is not int
            or data["format"] != 1
            or not isinstance(data.get("id"), str)
            or not data["id"]
            or any(type(data[k]) is not int or data[k] < 0 for k in ("calls", "rounds"))
            or (
                data["tokens"] is not None
                and (type(data["tokens"]) is not int or data["tokens"] < 0)
            )
            or type(data["elapsed"]) not in (float, int)
            or not math.isfinite(data["elapsed"])
            or data["elapsed"] < 0
        ):
            raise ValueError("Invalid shared account")
        account = cls(limit.tightened(Budget._load(data["limit"])))
        account.id = data["id"]
        account.rounds, account.calls = data["rounds"], data["calls"]
        account.tokens, account.elapsed = data["tokens"], data["elapsed"]
        return account

    @contextmanager
    def active(self) -> Iterator[float | None]:
        """Meter the union of active runs. Waiting for human input is idle time."""
        if not self._active:
            self._started = monotonic()
        self._active += 1
        try:
            limit = self.limit.seconds
            yield (
                None
                if limit is None
                else limit - self.elapsed - (monotonic() - self._started)
            )
        finally:
            self._active -= 1
            if not self._active:
                self.elapsed += monotonic() - self._started

    @property
    def remaining_calls(self) -> int | None:
        return (
            None
            if self.limit.tool_calls is None
            else max(0, self.limit.tool_calls - self.calls)
        )

    @property
    def remaining_tokens(self) -> int | None:
        if self.limit.tokens is None:
            return None
        if self.tokens is None:
            return 0
        return max(self.limit.tokens - self.tokens, 0)

    def claim(self, count: int) -> None:
        left = self.remaining_calls
        if self.remaining_tokens == 0 or (left is not None and count > left):
            raise Exhausted
        self.calls += count

    def offer(self, step: AgentRound, *, preview: bool) -> AgentRound:
        if self.rounds >= self.limit.rounds or self.remaining_tokens == 0:
            raise Exhausted
        remaining = minimum(step.remaining_tokens, self.remaining_tokens)
        return replace(
            step,
            final=step.final or (not preview and self.rounds + 1 == self.limit.rounds),
            remaining_tokens=remaining,
            remaining_calls=minimum(step.remaining_calls, self.remaining_calls),
            max_output_tokens=minimum(
                step.max_output_tokens, remaining, self.limit.max_output_tokens
            ),
        )

    def begin(self) -> None:
        if self.rounds >= self.limit.rounds or self.remaining_tokens == 0:
            raise Exhausted
        self.rounds += 1
        self._inflight += 1

    def settle(self, message: Reply | ModelError | None) -> None:
        self._inflight -= 1
        self.tokens = accumulate(self.tokens, message.tokens if message else None)

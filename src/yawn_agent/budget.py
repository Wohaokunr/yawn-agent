"""Optional task-wide accounting for related runs on the same event loop."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from time import perf_counter
from typing import TYPE_CHECKING, Any, TypeGuard
from uuid import uuid4

from .engine import AgentRound, StopRun, Totals, minimum
from .model import ModelError, Reply
from .tools import ToolLimits

if TYPE_CHECKING:
    from .checkpoint import Checkpoint, Pending

COUNTERS = tuple(f.name for f in fields(Totals))


def is_count(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def is_duration(value: object) -> TypeGuard[float]:
    return (
        (type(value) is float or type(value) is int)
        and math.isfinite(value)
        and value >= 0
    )


class Exhausted(StopRun):
    """No further business operation may be started."""

    def __init__(self, reason: str = "budget") -> None:
        super().__init__(reason)


def token_balance(
    limit: int | None, spent: int | None, *, more: bool = True
) -> int | None:
    """An exact fit can finish. Only a positive balance can start more work."""
    if limit is None:
        return None
    if spent is None:
        raise Exhausted("usage_missing")
    left = limit - spent
    if left < 0 or (more and not left):
        raise Exhausted
    return left


def batch_limits(first: ToolLimits, second: ToolLimits) -> ToolLimits:
    return ToolLimits(
        min(first.calls, second.calls),
        min(first.arguments, second.arguments),
        min(first.parallel, second.parallel),
    )


def accumulate(total: int | None, amount: int | None) -> int | None:
    if total is None or not is_count(amount):
        return None
    return total + amount


@dataclass(frozen=True, slots=True)
class Budget:
    rounds: int = 8
    seconds: float | None = None
    tokens: int | None = None
    batch: ToolLimits = field(default_factory=ToolLimits)
    tool_calls: int | None = None
    max_output_tokens: int | None = None
    model_seconds: float | None = None

    @classmethod
    def load(cls, data: dict[str, Any]) -> Budget:
        return cls(**{**data, "batch": ToolLimits(**data["batch"])})

    def tightened(self, original: Budget) -> Budget:
        """Intersect live limits with the original grant across every dimension."""
        return Budget(
            rounds=min(self.rounds, original.rounds),
            tool_calls=minimum(self.tool_calls, original.tool_calls),
            seconds=minimum(self.seconds, original.seconds),
            tokens=minimum(self.tokens, original.tokens),
            max_output_tokens=minimum(
                self.max_output_tokens, original.max_output_tokens
            ),
            model_seconds=minimum(self.model_seconds, original.model_seconds),
            batch=batch_limits(self.batch, original.batch),
        )

    def remaining(
        self,
        *,
        rounds: int,
        tool_calls: int,
        seconds: float,
        tokens: int | None = 0,
        original: Budget | None = None,
    ) -> tuple[Budget, Budget | None]:
        """Tighten a host-owned task limit and subtract its cumulative active usage."""

        if (
            any(not is_count(n) for n in (rounds, tool_calls))
            or not is_duration(seconds)
            or (tokens is not None and not is_count(tokens))
        ):
            raise ValueError("Invalid cumulative usage")
        cap = self.tightened(original) if original else self
        if cap.seconds is not None and seconds >= cap.seconds:
            raise asyncio.TimeoutError
        try:
            left, calls = cap._balance(rounds, tool_calls, tokens)
        except Exhausted:
            return cap, None
        return cap, replace(
            cap,
            rounds=cap.rounds - rounds,
            tool_calls=calls,
            seconds=cap.seconds - seconds if cap.seconds is not None else None,
            tokens=left,
        )

    def _balance(
        self, rounds: int, calls: int, tokens: int | None
    ) -> tuple[int | None, int | None]:
        left = token_balance(self.tokens, tokens)
        if rounds >= self.rounds:
            raise Exhausted
        return left, None if self.tool_calls is None else max(
            0, self.tool_calls - calls
        )

    def __post_init__(self) -> None:
        for name, value, lower in (
            ("rounds", self.rounds, 1),
            ("tokens", self.tokens, 1),
            ("tool_calls", self.tool_calls, 0),
            ("max_output_tokens", self.max_output_tokens, 1),
        ):
            if value is None and name != "rounds":
                continue
            if type(value) is not int or value < lower:
                raise ValueError(f"{name} must be an integer >= {lower}")
        for limit in (self.seconds, self.model_seconds):
            if limit is not None and (not is_duration(limit) or limit == 0):
                raise ValueError("Time limits must be finite and positive")


@dataclass(slots=True)
class _Usage:
    """Cumulative task counters. Both checkpoint and result take the same snapshot."""

    rounds: int = 0
    calls: int = 0
    attempts: int | None = 0
    repairs: int = 0
    reported_tokens: int = 0
    proposals: int = 0
    dispatched: int = 0
    reused: int = 0
    tokens: int | None = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0

    limit: Budget = field(kw_only=True)
    shared: SharedBudget | None = field(kw_only=True)

    def restore(self, state: Checkpoint) -> None:
        for name in COUNTERS:
            setattr(self, name, getattr(state, name))

    def totals(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in COUNTERS}

    def admission(self) -> tuple[asyncio.Lock | None, float | None]:
        if self.shared is None:
            return None, self.limit.model_seconds
        return self.shared.admission(self.limit)

    def handoff(
        self, waiting: tuple[Pending, ...], previous: Checkpoint | None
    ) -> None:
        if self.shared is None or not waiting:
            return
        self.shared.check(needs_round=True)
        for pending in waiting:
            if pending.wait.kind == "external" and not (
                previous and pending in previous.waiting
            ):
                self.shared.claim(1)

    def extend(self, rounds: int | None) -> None:
        if rounds is None:
            return
        if type(rounds) is not int or rounds < 1:
            raise ValueError("Invalid round limit")
        if rounds > self.limit.rounds:
            self.limit = replace(self.limit, rounds=rounds)

    def position(self, number: int) -> None:
        """A declined, reused or externally completed call occupies a local position."""
        self.calls = max(self.calls, number)

    def claim(self, *, final: bool) -> None:
        if self.shared:
            self.shared.claim(1, final=final)
        self.position(self.calls + 1)

    def reuse(self) -> None:
        self.reused += 1

    def dispatch(self) -> None:
        self.dispatched += 1

    def repair(self, maximum: int) -> bool:
        if self.repairs >= maximum or self.rounds >= self.limit.rounds:
            return False
        self.repairs += 1
        return True

    def begin(self) -> None:
        if self.shared:
            self.shared.begin()
        self.rounds += 1

    def settle(self, reply: Reply | ModelError | None) -> None:
        if self.shared:
            self.shared.settle(reply)
        self.attempts = accumulate(self.attempts, reply.attempts if reply else None)
        tokens = reply.tokens if reply else None
        known = reply.reported_tokens if reply and tokens is None else tokens
        if is_count(known):
            self.reported_tokens += known
        self.tokens = accumulate(self.tokens, tokens)
        self.input_tokens = accumulate(
            self.input_tokens, reply.input_tokens if reply else None
        )
        self.output_tokens = accumulate(
            self.output_tokens, reply.output_tokens if reply else None
        )
        if isinstance(reply, Reply):
            self.proposals += len(reply.tool_calls)

    def offer(
        self,
        *,
        final: bool = False,
        stopped: bool = False,
        preview: bool = False,
        resuming: bool = False,
    ) -> AgentRound:
        limit = self.limit
        tokens, calls = limit._balance(self.rounds, self.calls, self.tokens)
        return AgentRound(
            self.rounds - int(resuming),
            not resuming
            and (
                final
                or stopped
                or self.repairs > 0
                or (not preview and self.rounds + 1 == limit.rounds)
            ),
            stopped,
            tokens,
            calls if limit.batch.calls else 0,
            max_output_tokens=minimum(tokens, limit.max_output_tokens),
        )

    def preflight(
        self,
        step: AgentRound,
        *,
        handed_off: bool,
    ) -> tuple[AgentRound, ToolLimits]:
        shared = self.shared
        limits = self.limit.batch
        if shared:
            limits = batch_limits(limits, shared.limit.batch)
            # An external task already consumed its shared slot at handoff.
            if not handed_off:
                step = replace(
                    step,
                    remaining_calls=minimum(
                        step.remaining_calls, shared.remaining_calls
                    ),
                )
        return step, limits

    def check(self, *, more: bool) -> None:
        token_balance(self.limit.tokens, self.tokens, more=more)
        if self.shared:
            self.shared.check(more=more)


def validate_usage(data: dict[str, Any]) -> None:
    """Reject incomplete or invalid accounting before the host claims a snapshot."""
    for counter in COUNTERS:
        value = data.get(counter, -1)
        if value is None and counter in {
            "tokens",
            "input_tokens",
            "output_tokens",
            "attempts",
        }:
            continue
        if not is_count(value):
            raise ValueError("Invalid checkpoint counter")
    if (
        data["tokens"] is not None and data["tokens"] != data["reported_tokens"]
    ) or not is_duration(data["elapsed"]):
        raise ValueError("Invalid checkpoint usage")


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

    def admission(self, limit: Budget) -> tuple[asyncio.Lock | None, float | None]:
        """Only capped token accounting requires single-flight model requests."""
        return (
            self._meter if self.limit.tokens is not None else None,
            minimum(limit.model_seconds, self.limit.model_seconds),
        )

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
            + (perf_counter() - self._started if self._active else 0),
        }

    @classmethod
    def restore(cls, data: dict[str, Any], *, limit: Budget) -> SharedBudget:
        """Rebind a trusted, exclusively claimed account under today's ceiling."""
        if (
            type(data.get("format")) is not int
            or data["format"] != 1
            or not isinstance(data.get("id"), str)
            or not data["id"]
            or any(not is_count(data[k]) for k in ("calls", "rounds"))
            or (data["tokens"] is not None and not is_count(data["tokens"]))
            or not is_duration(data["elapsed"])
        ):
            raise ValueError("Invalid shared account")
        account = cls(limit.tightened(Budget.load(data["limit"])))
        account.id = data["id"]
        account.rounds, account.calls = data["rounds"], data["calls"]
        account.tokens, account.elapsed = data["tokens"], data["elapsed"]
        return account

    @contextmanager
    def active(self) -> Iterator[float | None]:
        """Meter the union of active runs. Waiting for human input is idle time."""
        if not self._active:
            self._started = perf_counter()
        self._active += 1
        try:
            limit = self.limit.seconds
            yield (
                None
                if limit is None
                else limit - self.elapsed - (perf_counter() - self._started)
            )
        finally:
            self._active -= 1
            if not self._active:
                self.elapsed += perf_counter() - self._started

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

    def check(self, *, more: bool = True, needs_round: bool = False) -> int | None:
        remaining = token_balance(self.limit.tokens, self.tokens, more=more)
        if needs_round and self.rounds >= self.limit.rounds:
            raise Exhausted
        if (
            self.limit.seconds is not None
            and self._active
            and self.elapsed + (perf_counter() - self._started) >= self.limit.seconds
        ):
            raise asyncio.TimeoutError
        return remaining

    def claim(self, count: int, *, final: bool = False) -> None:
        self.check(needs_round=not final)
        left = self.remaining_calls
        if type(count) is not int or count < 1:
            raise ValueError("Expected a positive call count")
        if left is not None and count > left:
            raise Exhausted
        self.calls += count

    def offer(self, step: AgentRound, *, preview: bool) -> AgentRound:
        remaining = minimum(step.remaining_tokens, self.check(needs_round=True))
        return replace(
            step,
            final=step.final or (not preview and self.rounds + 1 == self.limit.rounds),
            remaining_tokens=remaining,
            remaining_calls=minimum(step.remaining_calls, self.remaining_calls)
            if self.limit.batch.calls
            else 0,
            max_output_tokens=minimum(
                minimum(step.max_output_tokens, remaining), self.limit.max_output_tokens
            ),
        )

    def begin(self) -> None:
        self.check(needs_round=True)
        self.rounds += 1
        self._inflight += 1

    def settle(self, message: Reply | ModelError | None) -> None:
        self._inflight -= 1
        self.tokens = accumulate(self.tokens, message.tokens if message else None)

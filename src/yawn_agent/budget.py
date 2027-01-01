"""Optional task-wide accounting for related runs, one active event loop at a time."""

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
MODEL_COUNTS = ("tokens", "input_tokens", "output_tokens", "attempts")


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
            left = token_balance(cap.tokens, tokens)
            if rounds >= cap.rounds:
                raise Exhausted
        except Exhausted:
            return cap, None
        return cap, replace(
            cap,
            rounds=cap.rounds - rounds,
            tool_calls=cap._calls_left(tool_calls),
            seconds=cap.seconds - seconds if cap.seconds is not None else None,
            tokens=left,
        )

    def _calls_left(self, used: int) -> int | None:
        return None if self.tool_calls is None else max(0, self.tool_calls - used)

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
class _Meter:
    """One set of accounting rules for a task and its shared account."""

    limit: Budget
    rounds: int = field(default=0, init=False)
    calls: int = field(default=0, init=False)
    attempts: int | None = field(default=0, init=False)
    reported_tokens: int = field(default=0, init=False)
    tokens: int | None = field(default=0, init=False)
    input_tokens: int | None = field(default=0, init=False)
    output_tokens: int | None = field(default=0, init=False)

    def _require(self, *, more: bool = True, needs_round: bool = False) -> int | None:
        left = token_balance(self.limit.tokens, self.tokens, more=more)
        if needs_round and self.rounds >= self.limit.rounds:
            raise Exhausted
        return left

    def _bounds(
        self, tokens: int | None, preview: bool
    ) -> tuple[bool, int | None, int | None]:
        limit = self.limit
        final = not preview and self.rounds + 1 == limit.rounds
        calls = limit._calls_left(self.calls) if limit.batch.calls else 0
        return final, calls, minimum(tokens, limit.max_output_tokens)

    def _record(self, reply: Reply | ModelError | None) -> None:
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


@dataclass(slots=True)
class _Usage(_Meter):
    """A task adds tool settlement and repair counts to the model meter."""

    shared: SharedBudget | None = field(kw_only=True)
    repairs: int = field(default=0, init=False)
    proposals: int = field(default=0, init=False)
    dispatched: int = field(default=0, init=False)
    reused: int = field(default=0, init=False)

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
        self._record(reply)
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
        tokens = self._require(needs_round=True)
        last, calls, output = self._bounds(tokens, preview)
        return AgentRound(
            self.rounds - int(resuming),
            not resuming and (final or stopped or self.repairs > 0 or last),
            stopped,
            tokens,
            calls,
            max_output_tokens=output,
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
        self._require(more=more)
        if self.shared:
            self.shared.check(more=more)


def validate_usage(data: dict[str, Any]) -> None:
    """Reject incomplete or invalid accounting before the host claims a snapshot."""
    for counter in COUNTERS:
        value = data.get(counter, -1)
        if value is None and counter in MODEL_COUNTS:
            continue
        if not is_count(value):
            raise ValueError("Invalid checkpoint counter")
    if (
        data["tokens"] is not None and data["tokens"] != data["reported_tokens"]
    ) or not is_duration(data["elapsed"]):
        raise ValueError("Invalid checkpoint usage")


@dataclass(slots=True)
class SharedBudget(_Meter):
    """One live task account. A token cap serializes metering, never tool execution."""

    id: str = field(default_factory=lambda: uuid4().hex, init=False)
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

    def _totals(self) -> dict[str, Any]:
        """Only shared counters. A model still in flight has unknown usage."""
        return {
            "rounds": self.rounds,
            "calls": self.calls,
            "reported_tokens": self.reported_tokens,
            **{
                name: None if self._inflight else getattr(self, name)
                for name in MODEL_COUNTS
            },
        }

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
            **self._totals(),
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
            or "tokens" not in data
            or any(
                data.get(k) is not None and not is_count(data[k]) for k in MODEL_COUNTS
            )
            or not is_duration(data["elapsed"])
        ):
            raise ValueError("Invalid shared account")
        account = cls(limit.tightened(Budget.load(data["limit"])))
        account.id = data["id"]
        account.rounds, account.calls = data["rounds"], data["calls"]
        account.elapsed = data["elapsed"]
        # Older accounts know only the total. Unknown breakdowns stay unknown.
        for name in MODEL_COUNTS:
            setattr(account, name, data.get(name))
        known = data.get("reported_tokens", account.tokens or 0)
        if not is_count(known) or (
            account.tokens is not None and known != account.tokens
        ):
            raise ValueError("Invalid shared token usage")
        account.reported_tokens = known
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
                # A contended asyncio lock retains its loop after the last waiter.
                if self.limit.tokens is not None and not self._meter.locked():
                    self._meter = asyncio.Lock()

    @property
    def remaining_calls(self) -> int | None:
        return self.limit._calls_left(self.calls)

    @property
    def remaining_tokens(self) -> int | None:
        if self.limit.tokens is None:
            return None
        if self.tokens is None:
            return 0
        return max(self.limit.tokens - self.tokens, 0)

    def check(self, *, more: bool = True, needs_round: bool = False) -> int | None:
        remaining = self._require(more=more, needs_round=needs_round)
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
        final, calls, output = self._bounds(remaining, preview)
        final = step.final or final
        calls = minimum(step.remaining_calls, calls)
        output = minimum(step.max_output_tokens, output)
        if (
            step.final == final
            and step.remaining_tokens == remaining
            and step.remaining_calls == calls
            and step.max_output_tokens == output
        ):
            return step
        return replace(
            step,
            final=final,
            remaining_tokens=remaining,
            remaining_calls=calls,
            max_output_tokens=output,
        )

    def begin(self) -> None:
        self.check(needs_round=True)
        self.rounds += 1
        self._inflight += 1

    def settle(self, message: Reply | ModelError | None) -> None:
        self._inflight -= 1
        self._record(message)

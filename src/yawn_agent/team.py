"""Dependency scheduling and concurrency limits owned by the caller."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import ExitStack, asynccontextmanager, nullcontext
from graphlib import TopologicalSorter
from itertools import chain
from time import perf_counter
from typing import TYPE_CHECKING, Generic, TypeVar

from .concurrency import by_deadline, cancel_and_join, run_concurrent
from .engine import AgentResult
from .model import Message, ModelError
from .session import Decision, withhold

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
        Hashable,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from collections.abc import Set as AbstractSet
    from typing import Any

    from .events import Receipt
    from .session import AgentSession
    from .tools import Structured

T = TypeVar("T")
K = TypeVar("K")


class WorkerPool:
    """Share capacity on one event loop, in arrival order among eligible keys.

    The limits callback returns (total, per_key) on arrivals and releases.
    Reducing a limit never interrupts work or discards existing reservations.
    Reserve only while doing work. Leave the slot before waiting for children
    or for the user, so that a single worker can also serve a nested team.
    """

    def __init__(
        self, limits: Callable[[], tuple[int, int]], *, max_waiting: int | None = None
    ) -> None:
        if max_waiting is not None and (
            type(max_waiting) is not int or max_waiting < 0
        ):
            raise ValueError("Expected a nonnegative waiting limit")
        self._limits = limits
        self._max_waiting = max_waiting
        self._active: Counter[Hashable] = Counter()
        self._waiting: dict[asyncio.Event, Hashable] = {}
        self._blocked_at: tuple[int, int] | None = None

    def _capacity(self) -> tuple[int, int]:
        total, per_key = self._limits()
        if (
            type(total) is not int
            or type(per_key) is not int
            or min(total, per_key) < 1
        ):
            raise ValueError("Worker limits must be positive")
        return total, per_key

    def _admit(self, limits: tuple[int, int]) -> None:
        total, per_key = limits
        remaining = total - self._active.total()
        # With unchanged limits only the just-released slot can have become
        # available. A hot key must not force a full rescan on every arrival.
        if limits == self._blocked_at:
            remaining = min(remaining, 1)
        self._blocked_at = limits
        admitted = []
        for gate, key in self._waiting.items():
            if remaining <= 0:
                break
            if self._active[key] < per_key:
                admitted.append(gate)
                self._active[key] += 1
                remaining -= 1
        for gate in admitted:
            del self._waiting[gate]
            gate.set()

    @asynccontextmanager
    async def slot(self, key: Hashable) -> AsyncIterator[None]:
        """Acquire both limits together. Raise QueueFull only if forced to wait."""
        limits = self._capacity()
        if self._waiting and limits != self._blocked_at:
            self._admit(limits)
        total, per_key = limits
        gate = None
        if self._active.total() < total and self._active[key] < per_key:
            self._active[key] += 1
        else:
            if (
                self._max_waiting is not None
                and len(self._waiting) >= self._max_waiting
            ):
                raise asyncio.QueueFull
            gate = asyncio.Event()
            self._waiting[gate] = key
            self._blocked_at = limits
        try:
            if gate is not None:
                await gate.wait()
            yield
        finally:
            if gate is not None and not gate.is_set():
                del self._waiting[gate]
            else:
                self._active[key] -= 1
                if not self._active[key]:
                    del self._active[key]
                if self._waiting:
                    self._admit(self._capacity())


def ready_tasks(
    dependencies: Mapping[str, Iterable[str]],
    *,
    completed: AbstractSet[str] = frozenset(),
    active: AbstractSet[str] = frozenset(),
) -> list[str]:
    """Validate a DAG and return unclaimed work in declaration order."""
    graph = {name: frozenset(deps) for name, deps in dependencies.items()}
    for name, deps in graph.items():
        if not deps <= graph.keys():
            raise ValueError(f"Unknown dependency for {name}")
    TopologicalSorter(graph).prepare()
    return [
        name
        for name, deps in graph.items()
        if name not in active and name not in completed and deps <= completed
    ]


async def run_team(
    claim: Callable[[], tuple[list[K], bool]],
    work: Callable[[K], Coroutine[Any, Any, T]],
    settle: Callable[[list[T]], bool],
    *,
    current: Callable[[], Awaitable[bool]],
) -> bool:
    """Run each newly claimed wave, settling as soon as any member completes.

    The host atomically claims jobs and commits results. While authorized,
    settle successful peers before propagating a member failure. Revocation,
    a failed commit or cancellation drains every outstanding child on exit.
    """
    active: dict[K, asyncio.Task[T]] = {}
    try:
        while await current() is True:
            ready, finished = claim()
            if finished:
                return not active and not ready
            for name in ready:
                if name in active:
                    raise ValueError("Worker already active")
                active[name] = asyncio.create_task(work(name))
            if not active:
                break
            await asyncio.wait(active.values(), return_when=asyncio.FIRST_COMPLETED)
            if await current() is not True:
                break
            results = []
            failure = None
            for name, task in tuple(active.items()):
                if not task.done():
                    continue
                del active[name]
                if task.cancelled() or task.exception() is not None:
                    failure = failure or task
                else:
                    results.append(task.result())
            committed = not results or settle(results) is True
            if failure is not None:
                failure.result()
            if not committed:
                break
        return False
    finally:
        await cancel_and_join(active.values())


class Team(Generic[K]):
    """Named, independent sessions. Only explicit host messages cross owners."""

    def __init__(
        self, sessions: Mapping[K, AgentSession], *, pool: WorkerPool | None = None
    ):
        self._members = dict(sessions)
        self._check_members(self._members.values())
        self._pool = pool

    @staticmethod
    def _check_members(sessions: Iterable[AgentSession]) -> None:
        ids, accounts = set(), {}
        for session in sessions:
            if session._binding is None or id(session) in ids:
                raise ValueError("Use independent agent.session() instances")
            ids.add(id(session))
            shared = session._binding.shared
            if shared and accounts.setdefault(shared.id, shared) is not shared:
                raise ValueError("Restore each shared account only once")

    def __getitem__(self, name: K) -> AgentSession:
        return self._members[name]

    def __iter__(self) -> Iterator[K]:
        return iter(self._members)

    def join(self, name: K, session: AgentSession) -> None:
        """Bind an idle session explicitly. Never recycle a departed seat's history."""
        if (
            name in self._members
            or session.recovery == "busy"
            or not Decision(session).valid
        ):
            raise ValueError("Use a free name and an idle, authorized session")
        self._check_members(chain(self._members.values(), (session,)))
        self._members[name] = session

    def leave(self, name: K) -> None:
        """Revoke running work and fence queued requests even on same-session rejoin."""
        Decision.revoke(self._members.pop(name))

    def snapshot(self, *, only: Iterable[K] | None = None) -> dict[K, dict[str, Any]]:
        """Export idle members together, or just the seats committing a decision.

        Persist alongside the account and host state in one synchronous transaction.
        Pending Checkpoints still require the host's own approval and claim.
        """
        if isinstance(only, (str, bytes)):
            raise TypeError("Pass an iterable of member names")
        names = self._members if only is None else dict.fromkeys(only)
        return {k: self[k].snapshot() for k in names}

    def _owns(self, name: K, member: Decision) -> bool:
        return self._members.get(name) is member.session and member.valid

    async def _current(
        self, name: K, member: Decision, deadline: float | None = None
    ) -> bool:
        if not self._owns(name, member):
            return False
        binding = member.session._binding
        assert binding is not None
        if binding.current is None:
            return True
        if await by_deadline(binding.current(), deadline) is True:
            return self._owns(name, member)
        if member.worker and self._owns(name, member):
            Decision.revoke(member.session)
        return False

    async def tell(
        self, text: str, *, to: Iterable[K] | None = None
    ) -> dict[K, Receipt]:
        """Commit to idle histories. Return receipts only for in-flight inputs."""
        if isinstance(to, (str, bytes)):
            raise TypeError("Pass a list of recipients, even for one name")
        recipients = {k: Decision(self[k]) for k in (self if to is None else to)}
        for key, member in recipients.items():
            if not await self._current(key, member):
                raise ModelError("revoked")
        # Every recipient passes preflight before any message is published.
        for key, member in recipients.items():
            if not self._owns(key, member):
                raise RuntimeError("Recipient left")
            member.check_notice(text)
        message = Message("user", text)
        return {
            key: receipt
            for key, member in recipients.items()
            if (receipt := member.tell(message)) is not None
        }

    async def collect(
        self,
        prompts: Mapping[K, str],
        *,
        output: Structured[T] | type[T] | Callable[[K], Structured[T]] | None = None,
        context: Callable[[K], Sequence[Message]] | None = None,
        timeout: float | None = None,
        on_result: Callable[[K, AgentResult[T]], bool | None] | None = None,
    ) -> dict[K, AgentResult[T]]:
        """Collect independent decisions, rejecting overlapping work for one seat.

        Timeout covers admission, inference and authorization before on_result.
        The final access check for the aggregate has one more shared timeout.
        Synchronous on_result accepts a decision with None (or True if delivered).
        False rejects it. Without a callback only the final verified answers commit.
        """
        prompts = dict(prompts)
        members: dict[K, Decision[T]] = {k: Decision(self[k]) for k in prompts}
        width = (
            min(len(members), self._pool._capacity()[0]) if self._pool else len(members)
        )
        results: dict[K, AgentResult[T]] = {}
        deadline = None if timeout is None else perf_counter() + timeout

        async def work(name: K) -> None:
            member = members[name]

            async def admitted() -> str:
                if not self._owns(name, member):
                    return "revoked"
                async with self._pool.slot(name) if self._pool else nullcontext():
                    if not self._owns(name, member):
                        return "revoked"
                    contract = (
                        output(name)
                        if callable(output) and not isinstance(output, type)
                        else output
                    )
                    extra = context(name) if context is not None else ()
                    if not self._owns(name, member):
                        return "revoked"
                    await member.submit(prompts[name], contract, extra, deadline)
                if on_result is not None and not await self._current(name, member):
                    return "revoked"
                return ""

            try:
                reason = await by_deadline(admitted(), deadline)
            except asyncio.TimeoutError:
                reason = "timeout"
            except asyncio.QueueFull:
                if member.run is not None:
                    raise
                reason = "queue_full"
            except ModelError:
                reason = "unavailable"
            except asyncio.CancelledError:
                if self._owns(name, member):
                    raise
                reason = "revoked"
            if not self._owns(name, member):
                reason = "revoked"
            results[name] = member.finish(name, reason, on_result)

        async def recheck(name: K) -> None:
            result = results[name]
            if result.reason in {
                "revoked",
                "unavailable",
                "timeout",
                "queue_full",
                "rejected",
            }:
                return
            try:
                if not await self._current(name, members[name], deadline):
                    results[name] = withhold(result, "revoked")
            except asyncio.TimeoutError:
                results[name] = withhold(result, "timeout")
            except ModelError:
                results[name] = withhold(result, "unavailable")
            except asyncio.CancelledError:
                if self._owns(name, members[name]):
                    raise
                results[name] = withhold(result, "revoked")

        async def visit(each: Callable[[K], Awaitable[None]]) -> None:
            queue = iter(members)

            async def drain() -> None:
                worker = asyncio.current_task()
                assert worker is not None
                while True:
                    # Re-read the queue after each await. Abort closes admission.
                    try:
                        name = next(queue)
                    except StopIteration:
                        return
                    members[name].worker = worker
                    try:
                        await each(name)
                    finally:
                        members[name].worker = None

            def abort() -> None:
                nonlocal queue
                queue = iter(())
                for member in members.values():
                    member.abort()

            await run_concurrent((drain() for _ in range(width)), abort=abort)

        with ExitStack() as reservations:
            for member in members.values():
                reservations.enter_context(member)
            await visit(work)
            if any(
                seat.session._binding and seat.session._binding.current is not None
                for seat in members.values()
            ):
                deadline = None if timeout is None else perf_counter() + timeout
                await visit(recheck)
            ordered = {}
            for key, member in members.items():
                result = results.pop(key)
                if not self._owns(key, member):
                    result = withhold(result, "revoked")
                elif on_result is None and result.completed:
                    result = member.accept(key, result)
                ordered[key] = result
            return ordered

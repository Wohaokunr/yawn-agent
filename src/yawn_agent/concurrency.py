"""Bounded waits and sibling cleanup for both single runs and groups."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from inspect import iscoroutine
from time import perf_counter
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Collection,
        Coroutine,
        Hashable,
        Iterable,
        Mapping,
    )
    from collections.abc import Set as AbstractSet
    from typing import Any

T = TypeVar("T")
K = TypeVar("K")
V = TypeVar("V")


async def cancel_and_join(
    tasks: Iterable[asyncio.Future[Any]], *, pending: Iterable[asyncio.Future[Any]] = ()
) -> None:
    """Cancel tasks once. Join already-stopping pending tasks without cancelling again."""
    children = tuple(tasks)
    for task in children:
        task.cancel()
    joined = asyncio.gather(*children, *pending, return_exceptions=True)
    cancelled = False
    while not joined.done():
        try:
            await asyncio.wait((joined,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


@dataclass(slots=True)
class Interrupt:
    """The current worker can be interrupted once. Other owners only join it."""

    worker: asyncio.Future | None = field(default=None, init=False, repr=False)

    def interrupt(self) -> None:
        if self.worker is not None and self.worker is not asyncio.current_task():
            worker, self.worker = self.worker, None
            worker.cancel()


async def by_deadline(
    work: Awaitable[T], deadline: float | None, *, control: Interrupt | None = None
) -> T:
    """A timeout and a direct interruption must not both cancel the same cleanup."""
    if deadline is None:
        if control is not None:
            control.worker = asyncio.current_task()
        return await work
    timeout = deadline - perf_counter()
    if timeout <= 0 and iscoroutine(work):
        work.close()
        raise asyncio.TimeoutError
    task = asyncio.ensure_future(work)
    if control is not None:
        control.worker = task
    try:
        done, _ = await asyncio.wait((task,), timeout=max(timeout, 0))
        if not done or perf_counter() >= deadline:
            raise asyncio.TimeoutError
    except (asyncio.CancelledError, asyncio.TimeoutError):
        if control is None:
            await cancel_and_join((task,))
        else:
            control.interrupt()
            await cancel_and_join((), pending=(task,))
        raise
    return task.result()


async def run_concurrent(
    calls: Iterable[Coroutine[Any, Any, T]],
    *,
    stop: Callable[[list[asyncio.Task[T]]], Awaitable[None]] = cancel_and_join,
) -> list[T]:
    """Execute one independent interval, draining every sibling on first failure."""
    tasks = []
    try:
        for call in calls:
            tasks.append(asyncio.create_task(call))
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            # An error can interrupt its peers before this waiter resumes.
            for task in sorted(done, key=lambda item: item.cancelled()):
                task.result()
        return [task.result() for task in tasks]
    except BaseException:
        await stop(tasks)
        raise


async def map_bounded(
    keys: Collection[K],
    work: Callable[[K], Awaitable[T]],
    width: int,
    *,
    abort: Callable[[], None] | None = None,
) -> dict[K, T]:
    """Bound live tasks as well as active work. Callers own admission and results."""
    queue = deque(keys)
    results: dict[K, T] = {}

    async def drain() -> None:
        try:
            while queue:
                key = queue.popleft()
                results[key] = await work(key)
        except BaseException:
            queue.clear()
            raise

    async def stop(tasks: list[asyncio.Task[None]]) -> None:
        queue.clear()
        if abort is None:
            await cancel_and_join(tasks)
        else:
            # A reservation can already be cleaning up after leave or clear.
            abort()
            await cancel_and_join((), pending=tasks)

    await run_concurrent((drain() for _ in range(min(width, len(queue)))), stop=stop)
    return {key: results[key] for key in keys}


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

    async def map(
        self, work: Callable[[V], Awaitable[T]], items: Mapping[K, V]
    ) -> dict[K, T]:
        """Run independent inputs in this pool. A failure drains siblings before raising."""
        inputs = dict(items)

        async def visit(key: K) -> T:
            async with self.slot(key):
                return await work(inputs[key])

        return await map_bounded(inputs, visit, self._capacity()[0])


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

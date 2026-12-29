"""Dependency scheduling and concurrency limits owned by the caller."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from graphlib import TopologicalSorter
from inspect import iscoroutine
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
        Hashable,
        Iterable,
        Mapping,
    )
    from collections.abc import Set as AbstractSet
    from typing import Any

T = TypeVar("T")


class WorkerPool:
    """Share capacity on one event loop, in arrival order among eligible keys.

    The limits callback returns (total, per_key) on arrivals and releases.
    Reducing a limit never interrupts work or discards existing reservations.
    Reserve only while doing work. Leave the slot before waiting for children
    or for the user, so that a single worker can also serve a nested team.
    """

    def __init__(self, limits: Callable[[], tuple[int, int]]) -> None:
        self._limits = limits
        self._active: Counter[Hashable] = Counter()
        self._waiting: dict[asyncio.Event, Hashable] = {}

    def _admit(self) -> None:
        if not self._waiting:
            return
        total, per_key = self._limits()
        if total < 1 or per_key < 1:
            raise ValueError("Worker limits must be positive")
        remaining = total - self._active.total()
        for gate, key in tuple(self._waiting.items()):
            if remaining <= 0:
                break
            if self._active[key] < per_key:
                del self._waiting[gate]
                self._active[key] += 1
                remaining -= 1
                gate.set()

    @asynccontextmanager
    async def slot(self, key: Hashable) -> AsyncIterator[None]:
        """Acquire both limits together and release even if cancelled on wake."""
        gate = asyncio.Event()
        self._waiting[gate] = key
        try:
            self._admit()
            await gate.wait()
            yield
        finally:
            if not gate.is_set():
                del self._waiting[gate]
            else:
                self._active[key] -= 1
                if not self._active[key]:
                    del self._active[key]
                self._admit()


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


async def cancel_and_join(tasks: Iterable[asyncio.Future[Any]]) -> None:
    """Do not propagate a second parent cancellation into child finalizers."""
    children = tuple(tasks)
    if not children:
        return
    for task in children:
        task.cancel()
    joined = asyncio.gather(*children, return_exceptions=True)
    cancelled = False
    while not joined.done():
        try:
            await asyncio.wait((joined,))
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def bounded(work: Awaitable[T], timeout: float | None) -> T:
    """Join timed work even under repeated cancellation (including Python 3.10)."""
    if timeout is None:
        return await work
    if timeout <= 0 and iscoroutine(work):
        work.close()
        raise asyncio.TimeoutError
    task = asyncio.ensure_future(work)
    try:
        if timeout > 0:
            done, _ = await asyncio.wait((task,), timeout=timeout)
            if done:
                return task.result()
    except asyncio.CancelledError:
        await cancel_and_join((task,))
        raise
    await cancel_and_join((task,))
    if task.cancelled():
        raise asyncio.TimeoutError
    return task.result()


async def run_concurrent(calls: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Execute one independent interval, draining every sibling on first failure."""
    tasks = [asyncio.create_task(call) for call in calls]
    try:
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        return [task.result() for task in tasks]
    except BaseException:
        await cancel_and_join(tasks)
        raise


async def run_team(
    claim: Callable[[], tuple[list[str], bool]],
    work: Callable[[str], Coroutine[Any, Any, T]],
    settle: Callable[[list[T]], bool],
    *,
    current: Callable[[], Awaitable[bool]],
) -> bool:
    """Run each newly claimed wave, settling as soon as any member completes.

    The host atomically claims jobs and commits results. While authorized,
    settle successful peers before propagating a member failure. Revocation,
    a failed commit or cancellation drains every outstanding child on exit.
    """
    active: dict[str, asyncio.Task[T]] = {}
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

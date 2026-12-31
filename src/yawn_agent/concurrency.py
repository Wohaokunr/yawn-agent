"""Bounded waits and sibling cleanup for both single runs and groups."""

from __future__ import annotations

import asyncio
from inspect import iscoroutine
from time import perf_counter
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable
    from typing import Any

T = TypeVar("T")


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


async def by_deadline(work: Awaitable[T], deadline: float | None) -> T:
    """Drain on timeout, even if a late guard absorbs cancellation."""
    if deadline is None:
        return await work
    timeout = deadline - perf_counter()
    if timeout <= 0 and iscoroutine(work):
        work.close()
        raise asyncio.TimeoutError
    task = asyncio.ensure_future(work)
    try:
        done, _ = await asyncio.wait((task,), timeout=max(timeout, 0))
    except asyncio.CancelledError:
        await cancel_and_join((task,))
        raise
    if not done or perf_counter() >= deadline:
        await cancel_and_join((task,))
        raise asyncio.TimeoutError
    return task.result()


async def run_concurrent(
    calls: Iterable[Coroutine[Any, Any, T]], *, abort: Callable[[], None] | None = None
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
            for task in done:
                task.result()
        return [task.result() for task in tasks]
    except BaseException:
        if abort is not None:
            abort()
        await cancel_and_join(tasks)
        raise

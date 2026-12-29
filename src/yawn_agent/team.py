"""Dependency scheduling against explicit snapshots, with no global worker pool."""

from __future__ import annotations

import asyncio
from graphlib import TopologicalSorter
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
    from collections.abc import Set as AbstractSet
    from typing import Any

T = TypeVar("T")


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
    claim: Callable[[], tuple[list[str], bool]],
    work: Callable[[str], Coroutine[Any, Any, T]],
    settle: Callable[[list[T]], bool],
    *,
    current: Callable[[], Awaitable[bool]],
) -> bool:
    """Run each newly claimed wave, settling as soon as any member completes.

    The host atomically claims jobs and commits results. Revocation, a failed
    commit or cancellation drains every outstanding child before returning.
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
            done, _ = await asyncio.wait(
                active.values(), return_when=asyncio.FIRST_COMPLETED
            )
            if await current() is not True:
                break
            results = [task.result() for task in active.values() if task in done]
            active = {name: task for name, task in active.items() if task not in done}
            if settle(results) is not True:
                break
        return False
    finally:
        for task in active.values():
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)

"""Dependency scheduling and concurrency limits owned by the caller."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from graphlib import TopologicalSorter
from inspect import iscoroutine
from typing import TYPE_CHECKING, Generic, TypeVar

from .engine import AgentResult
from .model import Message, ModelError

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
        Hashable,
        Iterable,
        Mapping,
        Sequence,
    )
    from collections.abc import Set as AbstractSet
    from typing import Any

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
    claim: Callable[[], tuple[list[K], bool]],
    work: Callable[[K], Coroutine[Any, Any, T]],
    settle: Callable[[list[T]], bool],
    *,
    current: Callable[[], Awaitable[bool]] | None = None,
) -> bool:
    """Run each newly claimed wave, settling as soon as any member completes.

    The host atomically claims jobs and commits results. While authorized,
    settle successful peers before propagating a member failure. Revocation,
    a failed commit or cancellation drains every outstanding child on exit.
    """
    active: dict[K, asyncio.Task[T]] = {}
    try:
        while current is None or await current() is True:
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
            if current is not None and await current() is not True:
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
        if len({id(s) for s in sessions.values()}) != len(sessions):
            raise ValueError("Members must have independent sessions")
        if any(s._factory is None for s in sessions.values()):
            raise ValueError("Use agent.session() for team members")
        self._pool = pool

    def __getitem__(self, name: K) -> AgentSession:
        return self._members[name]

    def leave(self, name: K) -> None:
        """Exclude a member, including work waiting for a worker slot."""
        session = self._members.pop(name)
        if run := session._running:
            run.steer(kind="revoke", scope=run.scope)

    async def _current(self, name: K, session: AgentSession) -> bool:
        if self._members.get(name) is not session or session._revoked:
            return False
        assert session._factory is not None
        check = session._factory.keywords["current"]
        if check is not None and await check() is not True:
            return False
        return self._members.get(name) is session and not session._revoked

    async def tell(self, text: str, *, to: Iterable[K] | None = None) -> None:
        """Deliver one approved message to idle recipients. Never forward a run."""
        recipients = dict(self._members) if to is None else {k: self[k] for k in to}
        for key, session in recipients.items():
            if not await self._current(key, session):
                raise ModelError("revoked")
        if any(
            self._members.get(k) is not s or s._running or s.checkpoint or s._revoked
            for k, s in recipients.items()
        ):
            raise RuntimeError("Recipient left, busy or waiting")
        message = Message("user", text)
        for session in recipients.values():
            if session.history_chars:
                session._commit([*session.messages, message])
            else:
                session.messages.append(message)

    async def collect(
        self,
        prompts: Mapping[K, str],
        *,
        output: Structured[T] | Callable[[K], Structured[T]] | None = None,
        context: Callable[[K], Sequence[Message]] | None = None,
        timeout: float | None = None,
        on_result: Callable[[K, AgentResult[T]], None] | None = None,
    ) -> dict[K, AgentResult[T]]:
        """Collect private decisions in input order. No broadcast or implicit retry.

        Called once per completed member, on_result is a synchronous host commit
        point. Only expected model/timeout failures become per-member reasons.
        """
        tasks = {k: (self[k], text) for k, text in prompts.items()}
        results: dict[K, AgentResult[T]] = {}
        ready = list(tasks)

        def claim() -> tuple[list[K], bool]:
            nonlocal ready
            batch, ready = ready, []
            return batch, len(results) == len(tasks)

        async def decide(name: K) -> AgentResult[T]:
            session, text = tasks[name]
            if self._members.get(name) is not session or session._revoked:
                return AgentResult(reason="revoked")
            contract = output(name) if callable(output) else output
            result = await session.run(
                text, output=contract, context=context(name) if context else ()
            )
            if result.reason == "stop" and not await self._current(name, session):
                return AgentResult(reason="revoked")
            return result

        async def admitted(name: K) -> AgentResult[T]:
            if self._pool is None:
                return await decide(name)
            async with self._pool.slot(name):
                return await decide(name)

        async def work(name: K) -> tuple[K, AgentResult[T]]:
            try:
                return name, await bounded(admitted(name), timeout)
            except asyncio.TimeoutError:
                return name, AgentResult(reason="timeout")
            except ModelError:
                return name, AgentResult(reason="unavailable")

        def settle(batch: list[tuple[K, AgentResult[T]]]) -> bool:
            for key, result in batch:
                if key not in self._members:
                    result = AgentResult(reason="revoked")
                results[key] = result
                if on_result:
                    on_result(key, result)
            return True

        await run_team(claim, work, settle)
        for key, (session, _) in tasks.items():
            if results[key].reason == "stop" and not await self._current(key, session):
                results[key] = AgentResult(reason="revoked")
        return {key: results[key] for key in tasks}

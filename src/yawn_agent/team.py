"""Dependency scheduling and concurrency limits owned by the caller."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager, nullcontext
from graphlib import TopologicalSorter
from inspect import iscoroutine
from itertools import chain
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
        Iterator,
        Mapping,
        Sequence,
    )
    from collections.abc import Set as AbstractSet
    from typing import Any

    from .agent import AgentRun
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
        if max_waiting is not None and (type(max_waiting) is not int or max_waiting < 0):
            raise ValueError("Expected a nonnegative waiting limit")
        self._limits = limits
        self._max_waiting = max_waiting
        self._active: Counter[Hashable] = Counter()
        self._waiting: dict[asyncio.Event, Hashable] = {}

    def _capacity(self) -> tuple[int, int]:
        total, per_key = self._limits()
        if (
            type(total) is not int
            or type(per_key) is not int
            or min(total, per_key) < 1
        ):
            raise ValueError("Worker limits must be positive")
        return total, per_key

    def _admit(self) -> None:
        if not self._waiting:
            return
        total, per_key = self._capacity()
        remaining = total - self._active.total()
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
        gate = asyncio.Event()
        self._waiting[gate] = key
        try:
            self._admit()
            if (
                not gate.is_set()
                and self._max_waiting is not None
                and len(self._waiting) > self._max_waiting
            ):
                raise asyncio.QueueFull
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
        self._busy: dict[K, tuple[AgentSession, int]] = {}

    @staticmethod
    def _check_members(sessions: Iterable[AgentSession]) -> None:
        ids, accounts = set(), {}
        for session in sessions:
            if session._factory is None or id(session) in ids:
                raise ValueError("Use independent agent.session() instances")
            ids.add(id(session))
            shared = session._factory.keywords["shared"]
            if shared and accounts.setdefault(shared.id, shared) is not shared:
                raise ValueError("Restore each shared account only once")

    def __getitem__(self, name: K) -> AgentSession:
        return self._members[name]

    def __iter__(self) -> Iterator[K]:
        return iter(self._members)

    def join(self, name: K, session: AgentSession) -> None:
        """Bind an idle session explicitly. Never recycle a departed seat's history."""
        if name in self._members or session._running or session._revoked:
            raise ValueError("Use a free name and an idle, authorized session")
        self._check_members(chain(self._members.values(), (session,)))
        self._members[name] = session

    def leave(self, name: K) -> None:
        """Revoke running work and fence queued requests even on same-session rejoin."""
        session = self._members.pop(name)
        self._busy.pop(name, None)
        if run := session._running:
            run.steer(kind="revoke", scope=run.scope)
        else:
            session._epoch += 1

    def snapshot(self, *, only: Iterable[K] | None = None) -> dict[K, dict[str, Any]]:
        """Export idle members together, or just the seats committing a decision.

        Persist alongside the account and host state in one synchronous transaction.
        Pending Checkpoints still require the host's own approval and claim.
        """
        if isinstance(only, (str, bytes)):
            raise TypeError("Pass an iterable of member names")
        names = self._members if only is None else dict.fromkeys(only)
        if any(k in self._busy for k in names):
            raise RuntimeError("Decision still pending")
        return {k: self[k].snapshot() for k in names}

    def _member(self, name: K) -> tuple[AgentSession, int]:
        session = self[name]
        return session, session._epoch

    def _owns(self, name: K, member: tuple[AgentSession, int]) -> bool:
        session, epoch = member
        return (
            self._members.get(name) is session
            and session._epoch == epoch
            and not session._revoked
        )

    async def _current(
        self, name: K, member: tuple[AgentSession, int], timeout: float | None = None
    ) -> bool:
        if not self._owns(name, member):
            return False
        factory = member[0]._factory
        assert factory is not None
        check = factory.keywords["current"]
        return check is None or (
            await bounded(check(), timeout) is True and self._owns(name, member)
        )

    async def tell(
        self, text: str, *, to: Iterable[K] | None = None
    ) -> dict[K, Receipt]:
        """Commit to idle histories. Return receipts only for in-flight inputs."""
        if isinstance(to, (str, bytes)):
            raise TypeError("Pass a list of recipients, even for one name")
        recipients = {k: self._member(k) for k in (self if to is None else to)}
        for key, member in recipients.items():
            if not await self._current(key, member):
                raise ModelError("revoked")
        # Check the entire broadcast before publishing, with no intervening await.
        for key, member in recipients.items():
            session = member[0]
            if not self._owns(key, member) or session.checkpoint:
                raise RuntimeError("Recipient left or waiting")
            if run := session._running:
                run._check_steer(text, "note", run.scope)
        message = Message("user", text)
        receipts = {}
        for key, (session, _) in recipients.items():
            if run := session._running:
                receipts[key] = run.steer(text, scope=run.scope)
            else:
                session._commit([message])
        return receipts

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
        Return True from synchronous on_result only after actual delivery.
        """
        prompts = dict(prompts)
        members = {k: self._member(k) for k in prompts}
        if any(
            k in self._busy or s._running or s.checkpoint
            for k, (s, _) in members.items()
        ):
            raise RuntimeError("Member busy or waiting")
        width = (
            min(len(members), self._pool._capacity()[0]) if self._pool else len(members)
        )
        results: dict[K, AgentResult[T]] = {}
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        def remaining() -> float | None:
            return None if deadline is None else deadline - loop.time()

        async def admitted(name: K) -> AgentRun[T] | None:
            async with self._pool.slot(name) if self._pool else nullcontext():
                member = members[name]
                if not self._owns(name, member):
                    return None
                contract = (
                    output(name)
                    if callable(output) and not isinstance(output, type)
                    else output
                )
                extra = context(name) if context else ()
                if not self._owns(name, member):
                    return None
                run = member[0].turn(output=contract, context=extra)
                await run.run(prompts[name])
            return run if await self._current(name, member) else None

        async def work(name: K) -> None:
            member = members[name]
            run = None
            try:
                run = await bounded(admitted(name), remaining())
                result = run.result if run else AgentResult(reason="revoked")
                assert result is not None
            except asyncio.TimeoutError:
                result = AgentResult(reason="timeout")
            except ModelError:
                result = AgentResult(reason="unavailable")
            if not self._owns(name, member):
                result = AgentResult(reason="revoked")
            if self._busy.get(name) is member:
                del self._busy[name]
            if on_result:
                ack = on_result(name, result)
                if iscoroutine(ack):
                    ack.close()
                    raise TypeError("on_result must commit synchronously")
                if (
                    ack is True
                    and result.reason == "stop"
                    and run is not None
                    and self._owns(name, member)
                ):
                    run._delivered()
            results[name] = result

        async def recheck(name: K) -> None:
            if results[name].reason in {"revoked", "unavailable", "timeout"}:
                return
            try:
                if not await self._current(name, members[name], remaining()):
                    results[name] = AgentResult(reason="revoked")
            except asyncio.TimeoutError:
                results[name] = AgentResult(reason="timeout")
            except ModelError:
                results[name] = AgentResult(reason="unavailable")

        async def visit(each: Callable[[K], Awaitable[None]]) -> None:
            queue = iter(members)

            async def drain() -> None:
                for name in queue:
                    await each(name)

            await run_concurrent(drain() for _ in range(width))

        self._busy.update(members)
        try:
            await visit(work)
        finally:
            for key, member in members.items():
                if self._busy.get(key) is member:
                    del self._busy[key]
        deadline = None if timeout is None else loop.time() + timeout
        await visit(recheck)
        return {
            k: results[k] if self._owns(k, member) else AgentResult(reason="revoked")
            for k, member in members.items()
        }

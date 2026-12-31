"""Dependency scheduling and concurrency limits owned by the caller."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from graphlib import TopologicalSorter
from inspect import iscoroutine
from itertools import chain
from time import perf_counter
from typing import TYPE_CHECKING, Generic, TypeVar

from .context import _History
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
        if max_waiting is not None and (
            type(max_waiting) is not int or max_waiting < 0
        ):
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


async def _by_deadline(work: Awaitable[T], deadline: float | None) -> T:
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


@dataclass(slots=True)
class _Seat:
    session: AgentSession
    epoch: int
    worker: asyncio.Task | None = None
    pending: bool = True

    @property
    def current(self) -> Callable[[], Awaitable[bool]] | None:
        factory = self.session._factory
        assert factory is not None
        return factory.keywords["current"]


def _hidden(result: AgentResult[T], reason: str) -> AgentResult[T]:
    """Keep execution facts even if the decision is no longer publishable."""
    return replace(
        result,
        reason=reason,
        phase="authorization"
        if result.reason == "stop" and reason != "rejected"
        else result.phase,
        text="",
        issue=None,
        value=None,
        writes=(),
        waiting=(),
        planned=(),
        checks=(),
    )


def _accept(
    session: AgentSession,
    result: AgentResult[T],
    notify: Callable[[], bool | None] | None = None,
) -> AgentResult[T]:
    """Synchronously expose a consistent snapshot to the host or undo the append."""
    pending, session._draft = session._draft, None
    assert pending is not None
    previous, epoch = len(session.messages), session._epoch
    # Only a bounded transcript can evict earlier turns during this append.
    backup = list(session.messages) if notify and session.history_chars else None
    state, session.checkpoint = session.checkpoint, None
    accepted = False
    try:
        session._commit(pending)
        if notify is not None and notify() is False:
            return _hidden(result, "rejected")
        accepted = True
        return replace(result, committed=True)
    finally:
        if session._epoch != epoch:
            if state:
                session.checkpoint = state._detach()
        elif not accepted:
            if backup is not None:
                session.messages[:] = backup
            elif isinstance(session.messages, _History):
                session.messages.truncate(previous)
            else:
                del session.messages[previous:]
            session.checkpoint = state
        elif state:
            state._consume()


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
        if (
            name in self._members
            or session._running
            or session._seat
            or session._revoked
            or session._draft is not None
        ):
            raise ValueError("Use a free name and an idle, authorized session")
        self._check_members(chain(self._members.values(), (session,)))
        self._members[name] = session

    def leave(self, name: K) -> None:
        """Revoke running work and fence queued requests even on same-session rejoin."""
        session = self._members.pop(name)
        seat = session._seat
        if run := session._running:
            run.steer(kind="revoke", scope=run.scope)
        else:
            session._invalidate()
            if seat and seat.worker and seat.worker is not asyncio.current_task():
                seat.worker.cancel()

    def snapshot(self, *, only: Iterable[K] | None = None) -> dict[K, dict[str, Any]]:
        """Export idle members together, or just the seats committing a decision.

        Persist alongside the account and host state in one synchronous transaction.
        Pending Checkpoints still require the host's own approval and claim.
        """
        if isinstance(only, (str, bytes)):
            raise TypeError("Pass an iterable of member names")
        names = self._members if only is None else dict.fromkeys(only)
        return {k: self[k].snapshot() for k in names}

    def _member(self, name: K) -> _Seat:
        session = self[name]
        return _Seat(session, session._epoch)

    def _owns(self, name: K, member: _Seat) -> bool:
        session = member.session
        return (
            self._members.get(name) is session
            and session._epoch == member.epoch
            and not session._revoked
        )

    async def _current(
        self, name: K, member: _Seat, deadline: float | None = None
    ) -> bool:
        if not self._owns(name, member):
            return False
        check = member.current
        if check is None:
            return True
        if await _by_deadline(check(), deadline) is True:
            return self._owns(name, member)
        if member.session._seat is member and self._owns(name, member):
            member.session._invalidate()
        return False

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
            session = member.session
            if (
                not self._owns(key, member)
                or session.checkpoint
                or session._draft is not None
            ):
                raise RuntimeError("Recipient left or waiting")
            if run := session._running:
                run._check_steer(text, "note", run.scope)
            elif session.history_chars and len(text) > session.history_chars:
                raise ValueError("Notice exceeds recipient history limit")
        message = Message("user", text)
        receipts = {}
        for key, member in recipients.items():
            session = member.session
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
        Synchronous on_result accepts a decision with None (or True if delivered).
        False rejects it. Without a callback only the final verified answers commit.
        """
        prompts = dict(prompts)
        members = {k: self._member(k) for k in prompts}
        if any(
            seat.session._seat is not None
            or seat.session._running
            or seat.session.checkpoint
            or seat.session._draft is not None
            for seat in members.values()
        ):
            raise RuntimeError("Member busy or waiting")
        width = (
            min(len(members), self._pool._capacity()[0]) if self._pool else len(members)
        )
        results: dict[K, AgentResult[T]] = {}
        deadline = None if timeout is None else perf_counter() + timeout

        async def work(name: K) -> None:
            member = members[name]
            session = member.session
            run: AgentRun[T] | None = None

            async def admitted() -> str:
                nonlocal run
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
                    extra = context(name) if context else ()
                    if not self._owns(name, member):
                        return "revoked"
                    run = session.turn(output=contract, context=extra)
                    await run._start(
                        prompts[name],
                        False,
                        seat=member,
                        team_deadline=deadline,
                    )
                if on_result is not None and not await self._current(name, member):
                    return "revoked"
                return ""

            try:
                reason = await _by_deadline(admitted(), deadline)
            except asyncio.TimeoutError:
                reason = "timeout"
            except asyncio.QueueFull:
                if run is not None:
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
            result: AgentResult[T] = (
                run.result
                if run and run.result
                else AgentResult(reason=reason, phase="queue")
            )
            if reason:
                result = _hidden(result, reason)

            def notify() -> bool | None:
                assert on_result is not None
                ack = on_result(name, result)
                if iscoroutine(ack):
                    ack.close()
                if ack is not None and type(ack) is not bool:
                    raise TypeError("on_result must commit synchronously")
                if (
                    ack is True
                    and result.reason == "stop"
                    and run
                    and self._owns(name, member)
                ):
                    run._delivered()
                return ack

            if on_result is not None:
                member.pending = False
                if result.reason != "stop" and session._epoch == member.epoch:
                    session._draft = None
                if result.reason == "stop":
                    result = _accept(session, result, notify)
                else:
                    notify()
            results[name] = result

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
                    results[name] = _hidden(result, "revoked")
            except asyncio.TimeoutError:
                results[name] = _hidden(result, "timeout")
            except ModelError:
                results[name] = _hidden(result, "unavailable")
            except asyncio.CancelledError:
                if self._owns(name, members[name]):
                    raise
                results[name] = _hidden(result, "revoked")

        async def visit(each: Callable[[K], Awaitable[None]]) -> None:
            queue = iter(members)

            async def drain() -> None:
                worker = asyncio.current_task()
                assert worker is not None
                for name in queue:
                    members[name].worker = worker
                    try:
                        await each(name)
                    finally:
                        members[name].worker = None

            await run_concurrent(drain() for _ in range(width))

        # Reserve every session before yielding, including seats not yet in
        # the pool. A direct turn or a different Team must see the same owner.
        for member in members.values():
            member.session._seat = member
        try:
            await visit(work)
            # Without async guards the ownership pass below is the entire
            # publication check. No second wave of tasks is necessary.
            if any(seat.current is not None for seat in members.values()):
                deadline = None if timeout is None else perf_counter() + timeout
                await visit(recheck)
            ordered = {}
            for key, member in members.items():
                result = results.pop(key)
                if not self._owns(key, member):
                    result = _hidden(result, "revoked")
                elif on_result is None and result.reason == "stop":
                    result = _accept(member.session, result)
                ordered[key] = result
            return ordered
        finally:
            for member in members.values():
                if member.session._seat is member:
                    member.session._seat = None
                    if member.session._epoch == member.epoch:
                        member.session._draft = None

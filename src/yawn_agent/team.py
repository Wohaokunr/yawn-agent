"""Dependency scheduling and concurrency limits owned by the caller."""

from __future__ import annotations

import asyncio
import json
from collections import Counter, deque
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from graphlib import TopologicalSorter
from inspect import iscoroutine
from itertools import chain
from time import perf_counter
from typing import TYPE_CHECKING, Generic, TypeVar
from weakref import ref

from .budget import Budget, SharedBudget
from .collaboration import delegation, resolve, verified
from .concurrency import by_deadline, cancel_and_join, run_concurrent
from .engine import AgentResult, StopRun
from .events import Event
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

    from .definition import Agent
    from .events import Receipt
    from .model import Model
    from .session import AgentSession
    from .tools import Structured, ToolContext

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
    """A reusable roster, or an explicit group of host-owned sessions."""

    def __init__(
        self,
        sessions: Mapping[K, AgentSession] | None = None,
        *,
        members: Sequence[Agent] | None = None,
        leader: Agent | None = None,
        model: Model | None = None,
        budget: Budget | None = None,
        pool: WorkerPool | None = None,
    ):
        self._pool = pool
        self._sessions = dict(sessions) if sessions is not None else None
        self._agents: dict[str, Agent] = {}
        if self._sessions is not None:
            if any(x is not None for x in (members, leader, model, budget)):
                raise ValueError("Choose a roster or explicitly bound sessions")
            self._check_members(self._sessions.values())
            return
        if not members or leader is None or not any(a is leader for a in members):
            raise ValueError("Include the leader in members")
        self._leader = leader.name
        self._budget = budget or Budget(rounds=32, tool_calls=64, seconds=120)
        self._agents = resolve(members, model)

    @property
    def _members(self) -> dict[K, AgentSession]:
        if self._sessions is None:
            raise TypeError("Use Team(sessions) for explicit session operations")
        return self._sessions

    def session(self) -> TeamSession:
        """Bind fresh private conversations and a single shared work budget."""
        return TeamSession(self)

    async def run(
        self,
        message: str,
        *,
        check: Callable[[AgentResult], str | None] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> AgentResult:
        """Run an isolated goal. Retain session() for follow-ups and writes."""
        if any(t.writes for a in self._agents.values() for t in a.tools):
            raise ValueError("Keep team.session() to recover or reconcile writes")
        return await self.session().run(message, check=check, on_event=on_event)

    @staticmethod
    def _check_members(sessions: Iterable[AgentSession]) -> None:
        ids, accounts = set(), {}
        for session in sessions:
            if id(session) in ids:
                raise ValueError("Use independent agent.session() instances")
            ids.add(id(session))
            shared = session.binding.shared
            if shared and accounts.setdefault(shared.id, shared) is not shared:
                raise ValueError("Restore each shared account only once")

    def __getitem__(self, name: K) -> AgentSession:
        return self._members[name]

    def __iter__(self) -> Iterator[K]:
        return iter(self._members)

    def join(self, name: K, session: AgentSession) -> None:
        """Bind an idle session explicitly. Never recycle a departed seat's history."""
        if name in self._members or session.busy or session.epoch is None:
            raise ValueError("Use a free name and an idle, authorized session")
        self._check_members(chain(self._members.values(), (session,)))
        self._members[name] = session

    def leave(self, name: K) -> None:
        """Revoke running work and fence queued requests even on same-session rejoin."""
        self._members.pop(name)._revoke_member()

    def snapshot(self, *, only: Iterable[K] | None = None) -> dict[K, dict[str, Any]]:
        """Export idle members together, or just the seats committing a decision.

        Persist alongside the account and host state in one synchronous transaction.
        Pending Checkpoints still require the host's own approval and claim.
        """
        if isinstance(only, (str, bytes)):
            raise TypeError("Pass an iterable of member names")
        names = self._members if only is None else dict.fromkeys(only)
        return {k: self[k].snapshot() for k in names}

    async def tell(
        self, text: str, *, to: Iterable[K] | None = None
    ) -> dict[K, Receipt]:
        """Commit to idle histories. Return receipts only for in-flight inputs."""
        if isinstance(to, (str, bytes)):
            raise TypeError("Pass a list of recipients, even for one name")
        seats = self._members
        recipients = {
            key: (seats[key], seats[key].epoch) for key in (seats if to is None else to)
        }

        def owns(key: K) -> bool:
            seat, epoch = recipients[key]
            return epoch is not None and seat.epoch is epoch and seats.get(key) is seat

        for key, (seat, _) in recipients.items():
            current = seat.binding.current
            if not owns(key) or (
                current is not None and (await current() is not True or not owns(key))
            ):
                raise ModelError("revoked")
        # A later guard may have replaced an earlier seat. Check the whole
        # recipient list again before the first irreversible notification.
        for key, (seat, _) in recipients.items():
            if not owns(key):
                raise RuntimeError("Recipient left")
            seat.check_notice(text)
        message = Message("user", text)
        return {
            key: receipt
            for key, (seat, _) in recipients.items()
            if (receipt := seat.tell(message)) is not None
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
        seats = self._members
        return await self._collect(
            {name: (Decision(seats[name]), text) for name, text in prompts.items()},
            timeout,
            on_result,
            output=output,
            context=context,
        )

    async def _collect(
        self,
        requests: Mapping[K, tuple[Decision[T], str]],
        timeout: float | None,
        on_result: Callable[[K, AgentResult[T]], bool | None] | None,
        *,
        output: Structured[T] | type[T] | Callable[[K], Structured[T]] | None = None,
        context: Callable[[K], Sequence[Message]] | None = None,
    ) -> dict[K, AgentResult[T]]:
        """Reserve the whole wave, keep admission bounded and publish in input order."""
        pool = self._pool
        results: dict[K, AgentResult[T]] = {}

        async def submit(
            name: K, member: Decision[T], message: str, deadline: float | None
        ) -> bool:
            if pool and not member.valid:
                return False
            async with (
                member.slot if isinstance(member, Assignment) else AsyncExitStack()
            ) as slot:
                if pool:
                    await slot.enter_async_context(pool.slot(name))
                if not member.valid:
                    return False
                contract = (
                    output(name)
                    if callable(output) and not isinstance(output, type)
                    else output
                )
                extra = context(name) if context is not None else ()
                if not member.valid:
                    return False
                run = member.session.turn(output=contract, context=extra)
                if isinstance(member, Assignment) and member.observer is not None:
                    run.on_event = member.report
                await member.submit(run, message, deadline)
            return on_result is None or await member.current()

        async def visit(queue: deque[K], *, final: bool) -> None:
            deadline = None if timeout is None else perf_counter() + timeout

            async def drain() -> None:
                worker = asyncio.current_task()
                while queue:
                    name = queue.popleft()
                    member, message = requests[name]
                    member.worker = worker
                    try:
                        work = (
                            member.current()
                            if final
                            else submit(name, member, message, deadline)
                        )
                        reason = "" if await by_deadline(work, deadline) else "revoked"
                    except asyncio.TimeoutError:
                        reason = "timeout"
                    except asyncio.QueueFull:
                        if final or member.run is not None:
                            raise
                        reason = "queue_full"
                    except ModelError as error:
                        reason = (
                            "timeout"
                            if not final and str(error) == "timeout"
                            else "unavailable"
                        )
                    except asyncio.CancelledError:
                        if member.valid:
                            raise
                        reason = "revoked"
                    finally:
                        member.worker = None
                    if not member.valid:
                        reason = "revoked"
                    if not final:
                        results[name] = member.finish(name, reason, on_result)
                    elif reason:
                        results[name] = withhold(results[name], reason)

            if final and self._sessions is None:
                # A delegated wave shares the sender's live deadline. Its internal
                # parent checks do not need another set of tasks or timers.
                deadline = None
                await drain()
                return

            def abort() -> None:
                queue.clear()
                for member, _ in requests.values():
                    member.abort()

            await run_concurrent(
                (drain() for _ in range(min(width, len(queue)))), abort=abort
            )

        with ExitStack() as reservations:
            for member, _ in requests.values():
                reservations.enter_context(member)
            width = pool._capacity()[0] if pool else len(requests)
            await visit(deque(requests), final=False)
            # The host may have accepted an answer before a peer finished.
            guarded = deque(
                name
                for name, (member, _) in requests.items()
                if member.session.binding.current is not None
                and results[name].reason
                not in {"revoked", "unavailable", "timeout", "queue_full", "rejected"}
            )
            if guarded:
                await visit(guarded, final=True)
            ordered = {}
            for name, (member, _) in requests.items():
                result = results.pop(name)
                if not member.valid:
                    result = withhold(result, "revoked")
                elif on_result is None and result.completed:
                    result = member.session.accept(name, result)
                ordered[name] = result
            return ordered


@dataclass(slots=True, kw_only=True)
class Assignment(Decision):
    """A delegated decision borrows capacity only while its own work is running."""

    sender: str = ""
    parent: ToolContext | None = None
    failures: set[str] = field(default_factory=set)
    slot: AsyncExitStack = field(default_factory=AsyncExitStack)
    observer: Callable[[Event], None] | None = None

    def report(self, event: Event) -> None:
        if self.observer is None:
            return
        binding = self.session.binding
        assert binding.shared
        with suppress(Exception, asyncio.CancelledError):
            self.observer(
                replace(
                    event,
                    member=binding.agent.name,
                    team_id=binding.shared.id,
                    parent_id=self.parent.run_id if self.parent else event.parent_id,
                )
            )


class TeamSession:
    """One goal and its explicit follow-ups. Only the host owns the transcripts."""

    def __init__(self, team: Team):
        if not team._agents:
            raise TypeError("Define members and a leader to run a goal")
        self._team: Team[str] = team
        self.shared = SharedBudget(team._budget)
        # Session callbacks must not retain all conversations after the owner exits.
        owner = ref(self)

        async def send(name: str, prompts: dict[str, str], context: ToolContext) -> str:
            thread = owner()
            if thread is None:
                raise StopRun("inactive")
            return await thread._ask(name, prompts, context)

        def failures(name: str) -> set[str] | None:
            if (thread := owner()) and (task := thread[name].reserved(Assignment)):
                return task.failures
            return None

        self._sessions: dict[str, AgentSession] = {}
        for name, agent in team._agents.items():

            async def current(member: str = name) -> bool:
                thread = owner()
                if thread is None:
                    return False
                task = thread[member].reserved(Assignment)
                if task and task.parent:
                    check = task.parent.current
                    return check is not None and await check()
                return True

            tools = [verified(t, name, failures) for t in agent.tools]
            if agent.peers:
                tools.append(delegation(agent, team._agents, send))
            if tools:
                agent = replace(agent, tools=tools)
            self._sessions[name] = agent.session(
                scope=f"{self.shared.id}/{name}",
                shared=self.shared,
                current=current,
            )

    def __getitem__(self, name: str) -> AgentSession:
        return self._sessions[name]

    async def _ask(
        self, name: str, prompts: dict[str, str], context: ToolContext
    ) -> str:
        assignment = self[name].reserved(Assignment)
        if assignment is None:
            raise StopRun("inactive")
        ancestors = {name}
        owner = assignment
        while owner and owner.sender:
            ancestors.add(owner.sender)
            owner = self[owner.sender].reserved(Assignment)

        def record(target: str, kind: str, status: str) -> None:
            assignment.report(
                Event(
                    kind,
                    context.step,
                    run_id=context.run_id,
                    task_id=context.task_id,
                    target=target,
                    status=status,
                ),
            )

        for target in prompts:
            status = "follow_up" if self[target].messages else "new"
            if target in ancestors:
                status = "cycle"
            elif self[target].recovery != "none":
                status = "busy"
            record(target, "request", status)
            if status in {"cycle", "busy"}:
                raise StopRun(status)

        if context.current is None or not await context.current():
            raise StopRun("revoked")
        # The sender retains its exclusive conversation, but no worker slot.
        slot = assignment.slot
        await slot.aclose()
        remaining = (
            None if context.deadline is None else context.deadline - perf_counter()
        )
        requests = {
            target: (
                Assignment(
                    self[target],
                    sender=name,
                    parent=context,
                    observer=assignment.observer,
                ),
                message,
            )
            for target, message in prompts.items()
        }
        results = await self._decide(requests, remaining)
        for target, result in results.items():
            record(target, "response", result.reason)
        for result in results.values():
            if not result.completed or not result.committed:
                raise StopRun(result.reason)
        if self._team._pool:
            try:
                await slot.enter_async_context(self._team._pool.slot(name))
            except asyncio.QueueFull:
                raise StopRun("queue_full") from None
        return json.dumps({n: r.text for n, r in results.items()}, ensure_ascii=False)

    async def _decide(
        self,
        requests: dict[str, tuple[Assignment, str]],
        timeout: float | None,
        check: Callable[[AgentResult], str | None] | None = None,
    ) -> dict[str, AgentResult]:
        blocker = None

        def approve(name: str, result: AgentResult) -> bool | None:
            nonlocal blocker
            if not result.completed:
                return None
            if requests[name][0].failures:
                return False
            if check is not None:
                blocker = check(result)
                if blocker is not None:
                    if iscoroutine(blocker):
                        blocker.close()
                    if not isinstance(blocker, str) or not blocker.strip():
                        raise TypeError("check must return None or a nonempty reason")
                    return False
            return None

        results = await self._team._collect(requests, timeout, approve)
        for name, result in results.items():
            if result.reason == "rejected":
                results[name] = replace(
                    result,
                    reason="blocked" if blocker else "tool_failed",
                    phase="validate",
                    text=blocker or "",
                )
        return results

    async def run(
        self,
        message: str,
        *,
        check: Callable[[AgentResult], str | None] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> AgentResult:
        """Submit a goal. A synchronous check may return a safe blocking reason."""
        if any(s.recovery != "none" for s in self._sessions.values()):
            raise RuntimeError("Team busy or waiting for recovery")
        name = self._team._leader
        leader = Assignment(self[name], observer=on_event)
        reason = "failed"
        try:
            with self.shared.active() as left:
                results = await self._decide({name: (leader, message)}, left, check)
            result = results[name]
            reason = result.reason
            return result
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        finally:
            leader.report(
                Event(
                    "team_end",
                    self.shared.rounds,
                    status=reason,
                    tokens=self.shared.tokens,
                    calls=self.shared.calls,
                ),
            )

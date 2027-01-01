"""Autonomous collaboration and explicit collection of host-owned sessions."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from inspect import iscoroutine
from itertools import chain
from time import perf_counter
from typing import TYPE_CHECKING, Generic, TypeVar
from weakref import ref

from .budget import Budget, SharedBudget
from .collaboration import delegation, resolve
from .concurrency import WorkerPool, map_bounded
from .definition import AgentSession
from .engine import AgentResult, StopRun
from .events import Event
from .integrations import Models, check_model
from .model import Message, ModelError
from .session import Decision, withhold

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Collection,
        Iterable,
        Iterator,
        Mapping,
        Sequence,
    )
    from typing import Any

    from .agent import AgentRun
    from .definition import Agent
    from .events import Receipt
    from .integrations import Route
    from .model import Model
    from .tools import Structured, ToolContext

T = TypeVar("T")
K = TypeVar("K")


class Team(Generic[T]):
    """A reusable collaboration policy, independent of any conversation."""

    def __init__(
        self,
        members: Sequence[Agent],
        *,
        leader: Agent[T],
        model: Model | Route | None = None,
        peers: Mapping[str, Collection[str]] | None = None,
        allowed_tools: Mapping[str, Collection[str]] | None = None,
        budget: Budget | None = None,
        pool: WorkerPool | None = None,
    ):
        check_model(model)
        if not any(a is leader for a in members):
            raise ValueError("Include the leader in members")
        self._leader = leader.name
        self._budget = budget or Budget(rounds=32, tool_calls=64, seconds=120)
        self._bind = partial(SessionGroup, pool=pool)
        self._agents = resolve(members, model, peers, allowed_tools)

    def session(self) -> TeamSession[T]:
        """Bind fresh private conversations and a single shared work budget."""
        return TeamSession(self)

    async def run(
        self,
        message: str,
        *,
        check: Callable[[AgentResult[T]], str | None] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> AgentResult[T]:
        """Run an isolated goal. Retain session() for follow-ups and writes."""
        if any(t.writes for a, _ in self._agents.values() for t in a.tools):
            raise ValueError("Keep team.session() to recover or reconcile writes")
        return await self.session().run(message, check=check, on_event=on_event)


class SessionGroup(Generic[K]):
    """Host-owned conversations with explicit broadcast and acceptance."""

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
            if not isinstance(session, AgentSession):
                raise TypeError("Use agent.session() for each member")
            if id(session) in ids:
                raise ValueError("Use independent agent.session() instances")
            ids.add(id(session))
            shared = session._grant.shared
            if shared and accounts.setdefault(shared.id, shared) is not shared:
                raise ValueError("Restore each shared account only once")

    def __getitem__(self, name: K) -> AgentSession:
        return self._members[name]

    def __iter__(self) -> Iterator[K]:
        return iter(self._members)

    def _holds(self, name: K, epoch: object | None) -> bool:
        """Every seat has a unique generation, even after same-session rejoin."""
        seat = self._members.get(name)
        return seat is not None and epoch is not None and seat.epoch is epoch

    def join(self, name: K, session: AgentSession) -> None:
        """Bind an idle session explicitly. Never recycle a departed seat's history."""
        if name in self._members or session.busy or session.epoch is None:
            raise ValueError("Use a free name and an idle, authorized session")
        self._check_members(chain(self._members.values(), (session,)))
        self._members[name] = session

    def leave(self, name: K) -> None:
        """Revoke running work and fence queued requests even on same-session rejoin."""
        self._members.pop(name)._withdraw()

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

        for key, (seat, epoch) in recipients.items():
            current = seat._grant.current
            if not self._holds(key, epoch) or (
                current is not None
                and (await current() is not True or not self._holds(key, epoch))
            ):
                raise ModelError("revoked")
        # A later guard may have replaced an earlier seat. Check the whole
        # recipient list again before the first irreversible notification.
        for key, (seat, epoch) in recipients.items():
            if not self._holds(key, epoch):
                raise RuntimeError("Recipient left")
            seat._check_notice(text)
        message = Message("user", text)
        return {
            key: receipt
            for key, (seat, _) in recipients.items()
            if (receipt := seat._tell(message)) is not None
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
        requests: dict[K, Decision[T]] = {
            key: Decision(self[key], text) for key, text in prompts.items()
        }

        def prepare(key: K, slot: AsyncExitStack) -> AgentRun[T]:
            contract = (
                output(key)
                if callable(output) and not isinstance(output, type)
                else output
            )
            extra = context(key) if context is not None else ()
            return requests[key].session.turn(output=contract, context=extra)

        return await self._collect(requests, prepare, on_result, timeout=timeout)

    async def _admit(self, name: K, slot: AsyncExitStack) -> None:
        """Initial admission and return from a child use the same pool and key."""
        if self._pool:
            await slot.enter_async_context(self._pool.slot(name))

    async def _collect(
        self,
        requests: Mapping[K, Decision[T]],
        prepare: Callable[[K, AsyncExitStack], AgentRun[T]],
        on_result: Callable[[K, AgentResult[T]], bool | None] | None,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
        models: Models | None = None,
    ) -> dict[K, AgentResult[T]]:
        """Reserve the whole wave before admission. A parent deadline never restarts."""
        pool = self._pool
        aborted = False

        def active(name: K, member: Decision[T]) -> bool:
            return member.valid and self._holds(name, member.session.epoch)

        async def submit(name: K, member: Decision[T]) -> bool:
            if pool and not active(name, member):
                return False
            async with AsyncExitStack() as slot:
                await self._admit(name, slot)
                if not active(name, member):
                    return False
                run = prepare(name, slot)
                if not active(name, member):
                    return False
                await member.submit(run, due, active_models)
            # Cancellation may have been translated by the provider. Never begin
            # a new authorization or host transaction once the batch is stopped.
            return not aborted and (on_result is None or await member.current())

        async def attempt(name: K, member: Decision[T], *, final: bool = False) -> str:
            # Classify failures on the worker. A timed join yields to other seats,
            # including ones which might be ready to dispatch a write.
            try:
                ok = await member.current() if final else await submit(name, member)
                return "" if ok else "revoked"
            except ModelError as error:
                if not final and str(error) == "timeout":
                    return "timeout"
                return "unavailable"
            except asyncio.QueueFull:
                if not final and member.run is None:
                    return "queue_full"
                abort()
                raise
            except (asyncio.TimeoutError, asyncio.CancelledError):
                raise
            except BaseException:
                abort()
                raise

        async def execute(name: K) -> AgentResult[T]:
            member = requests[name]
            if aborted:
                raise asyncio.CancelledError
            reason = await member.wait(attempt(name, member), due)
            if not active(name, member):
                reason = "revoked"
            try:
                return member.finish(name, reason, None if aborted else on_result)
            except BaseException:
                abort()
                raise

        async def recheck(name: K) -> AgentResult[T]:
            member = requests[name]
            reason = await member.wait(
                attempt(name, member, final=True), review_deadline
            )
            result = results[name]
            return withhold(result, reason) if reason else result

        def abort() -> None:
            nonlocal aborted
            if aborted:
                return
            aborted = True
            for member in requests.values():
                member.interrupt()

        async with AsyncExitStack() as reservations:
            active_models = models or await reservations.enter_async_context(Models())
            for member in requests.values():
                reservations.enter_context(member)
            width = pool._capacity()[0] if pool else len(requests)
            due = deadline if timeout is None else perf_counter() + timeout
            results = await map_bounded(requests, execute, width, abort=abort)
            # A previously accepted answer may have lost permission while its peers ran.
            guarded = [
                name
                for name, member in requests.items()
                if member.session._grant.current is not None
                and results[name].reason
                not in {"revoked", "unavailable", "timeout", "queue_full", "rejected"}
            ]
            if guarded:
                if deadline is not None:
                    # Internal parent checks share the sender's deadline.
                    review_deadline = None
                    for name in guarded:
                        results[name] = await recheck(name)
                else:
                    review_deadline = (
                        None if timeout is None else perf_counter() + timeout
                    )
                    results.update(
                        await map_bounded(guarded, recheck, width, abort=abort)
                    )
            for name, member in requests.items():
                result = results[name]
                if not active(name, member):
                    results[name] = withhold(result, "revoked")
                elif on_result is None and result.completed:
                    results[name] = member.session._accept(name, result)
            return results


@dataclass(slots=True, kw_only=True)
class Assignment(Decision):
    """A delegated decision borrows capacity only while its own work is running."""

    sender: str = ""
    parent: ToolContext | None = None
    slot: AsyncExitStack | None = field(default=None, init=False, repr=False)
    observer: Callable[[Event], None] | None = None

    def __post_init__(self) -> None:
        self.failures = set()

    def report(self, event: Event) -> None:
        if self.observer is None:
            return
        binding = self.session._grant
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


class TeamSession(Generic[T]):
    """One goal and its explicit follow-ups. Only the host owns the transcripts."""

    def __init__(self, team: Team[T]):
        self._leader = team._leader
        self.shared = SharedBudget(team._budget)
        # Session callbacks must not retain all conversations after the owner exits.
        owner = ref(self)

        async def send(name: str, prompts: dict[str, str], context: ToolContext) -> str:
            thread = owner()
            if thread is None:
                raise StopRun("inactive")
            return await thread._ask(name, prompts, context)

        sessions: dict[str, AgentSession] = {}
        for name, (agent, spec) in team._agents.items():

            async def current(member: str = name) -> bool:
                thread = owner()
                if thread is None:
                    return False
                task = thread[member]._reserved(Assignment)
                if task and task.parent:
                    check = task.parent.current
                    return check is not None and await check()
                return True

            scope = f"{self.shared.id}/{name}"
            if spec:

                def available(run_id: str, member: str = name) -> bool:
                    thread = owner()
                    job = thread[member]._reserved(Assignment) if thread else None
                    return (
                        job is not None
                        and job.run is not None
                        and job.run.run_id == run_id
                    )

                agent = replace(
                    agent, tools=(*agent.tools, delegation(name, spec, available, send))
                )
            sessions[name] = agent.session(
                scope=scope,
                shared=self.shared,
                current=current,
            )

        self._sessions: SessionGroup[str] = team._bind(sessions)

    def __getitem__(self, name: str) -> AgentSession:
        return self._sessions[name]

    @property
    def recovery(self) -> dict[str, str]:
        """Only busy members and conversations requiring host intervention."""
        return {
            name: action
            for name in self._sessions
            if (action := self[name].recovery) != "none"
        }

    async def _ask(
        self, name: str, prompts: dict[str, str], context: ToolContext
    ) -> str:
        assignment = self[name]._reserved(Assignment)
        if (
            assignment is None
            or assignment.slot is None
            or assignment.run is None
            or assignment.run.run_id != context.run_id
        ):
            raise StopRun("inactive")
        targets = {target: self[target].epoch for target in prompts}

        def check_targets() -> None:
            if not all(
                self._sessions._holds(target, epoch)
                for target, epoch in targets.items()
            ):
                raise StopRun("revoked")

        ancestors = {name}
        owner = assignment
        while owner and owner.sender:
            ancestors.add(owner.sender)
            owner = self[owner.sender]._reserved(Assignment)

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
        check_targets()
        requests = {
            target: Assignment(
                self[target],
                message,
                sender=name,
                parent=context,
                observer=assignment.observer,
            )
            for target, message in prompts.items()
        }
        results = await self._decide(
            requests, context.deadline, models=assignment.run._models
        )
        for target, result in results.items():
            record(target, "response", result.reason)
        for result in results.values():
            if not result.completed or not result.committed:
                raise StopRun(result.reason)
        try:
            await self._sessions._admit(name, slot)
        except asyncio.QueueFull:
            raise StopRun("queue_full") from None
        if not await context.current():
            raise StopRun("revoked")
        check_targets()
        return json.dumps({n: r.text for n, r in results.items()}, ensure_ascii=False)

    async def _decide(
        self,
        requests: dict[str, Assignment],
        deadline: float | None,
        check: Callable[[AgentResult[T]], str | None] | None = None,
        *,
        models: Models | None = None,
    ) -> dict[str, AgentResult]:
        rejected: dict[str, str] = {}

        def prepare(name: str, slot: AsyncExitStack) -> AgentRun:
            job = requests[name]
            job.slot = slot
            run = job.session.turn()
            if job.observer is not None:
                run.on_event = job.report
            return run

        def approve(name: str, result: AgentResult) -> bool | None:
            if not result.completed:
                return None
            if requests[name].failures:
                rejected[name] = ""
                return False
            if check is not None:
                blocker = check(result)
                if blocker is not None:
                    if iscoroutine(blocker):
                        blocker.close()
                    if not isinstance(blocker, str) or not blocker.strip():
                        raise TypeError("check must return None or a nonempty reason")
                    rejected[name] = blocker
                    return False
            return None

        results = await self._sessions._collect(
            requests, prepare, approve, deadline=deadline, models=models
        )
        for name, blocker in rejected.items():
            result = results[name]
            if result.reason == "rejected":
                results[name] = replace(
                    result,
                    reason="blocked" if blocker else "tool_failed",
                    phase="validate",
                    text=blocker,
                )
        return results

    async def run(
        self,
        message: str,
        *,
        check: Callable[[AgentResult[T]], str | None] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> AgentResult[T]:
        """Submit a goal. A synchronous check may return a safe blocking reason."""
        if self.recovery:
            raise RuntimeError("Team busy or waiting for recovery")
        name = self._leader
        leader = Assignment(self[name], message, observer=on_event)
        reason = "failed"
        try:
            with self.shared.active() as left:
                deadline = None if left is None else perf_counter() + left
                results = await self._decide({name: leader}, deadline, check)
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
                    **self.shared._totals(),
                ),
            )

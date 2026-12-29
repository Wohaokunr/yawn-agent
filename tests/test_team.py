import asyncio
import unittest
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Budget,
    ModelError,
    Reply,
    SharedBudget,
    Team,
    ToolCall,
    Wait,
    tool,
)
from yawn_agent.team import WorkerPool, ready_tasks, run_team


class ReadModel:
    async def complete(self, request):
        last = request.messages[-1]
        if last.role == "tool" or not request.tools:
            return Reply(last.text)
        return Reply(tool_calls=(ToolCall("id", "read", "{}"),))


class WorkerPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_parent_clear_at_dispatch_stops_nested_child_only_in_old_scope(self):
        calls = []

        @tool
        def read():
            calls.append("read")
            return "data"

        session = AgentSession()
        agent = Agent(ReadModel(), (read,))
        shared = SharedBudget(Budget())
        allowed = frozenset({"read"})
        event = ""

        def observe(item):
            nonlocal event
            event = item.kind
            if event == "tool" and interrupt == "tool":
                session.clear()

        async def current():
            if event == "permission" and interrupt == "permission":
                await asyncio.sleep(0)
                session.clear()
            return True

        for interrupt in ("permission", "tool", ""):
            parent = AgentRun(
                agent, session, current=current, shared=shared, on_event=observe
            )
            child = parent.child(agent, allowed_tools=allowed)
            worker = child.child(agent, allowed_tools=allowed)
            result = await worker.run("request")
            self.assertEqual(result.reason, "revoked" if interrupt else "stop")
            self.assertEqual(calls, [] if interrupt else ["read"])

    async def test_rechecks_limits_and_skips_only_saturated_keys(self):
        limits = 2, 1
        pool = WorkerPool(lambda: limits)
        started = []

        async def work(key, label):
            async with pool.slot(key):
                started.append(label)

        async with pool.slot("a"):
            first = asyncio.create_task(work("a", 1))
            second = asyncio.create_task(work("a", 2))
            await asyncio.sleep(0)
            async with pool.slot("b"):
                self.assertEqual(started, [])
                limits = 1, 2
            await asyncio.sleep(0)
            self.assertEqual(started, [])
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(started, [1, 2])

    async def test_cancellation_while_queued_and_after_reservation(self):
        pool = WorkerPool(lambda: (1, 1))

        async def work():
            async with pool.slot("a"):
                self.fail("cancelled worker ran")

        async with pool.slot("a"):
            cancelled = asyncio.create_task(work())
            selected = asyncio.create_task(work())
            await asyncio.sleep(0)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
        selected.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await selected

        async def next_job():
            async with pool.slot("a"):
                return True

        self.assertTrue(await asyncio.wait_for(next_job(), 1))

    async def test_repeated_cancellation_during_member_cleanup(self):
        ready, closing, release, done = [asyncio.Event() for _ in range(4)]

        async def work(name):
            try:
                ready.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                done.set()

        task = asyncio.create_task(
            run_team(
                lambda: (["job"], False),
                work,
                lambda _: True,
                current=AsyncMock(return_value=True),
            )
        )
        await ready.wait()
        task.cancel()
        await closing.wait()
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(done.is_set())

    async def test_approved_partial_results_survive_peer_error_or_cancellation(self):
        await self.check_peer_failure(LookupError)
        await self.check_peer_failure(asyncio.CancelledError)

    async def check_peer_failure(self, failure):
        pool = WorkerPool(lambda: (1, 1))
        started, closed = asyncio.Event(), asyncio.Event()
        completed = []

        async def work(name):
            if name == "slow":
                async with pool.slot("owner"):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        closed.set()
            await started.wait()
            if name == "failed":
                raise failure
            return name

        def settle(results):
            completed.extend(results)
            return True

        with self.assertRaises(failure):
            await run_team(
                lambda: (["slow", "failed", "success"], False),
                work,
                settle,
                current=AsyncMock(return_value=True),
            )
        self.assertEqual(completed, ["success"])
        self.assertTrue(closed.is_set())

        async def next_job():
            async with pool.slot("owner"):
                return True

        self.assertTrue(await asyncio.wait_for(next_job(), 1))

    async def test_waiting_member_releases_single_slot_before_resuming(self):
        @tool
        def read():
            return "approved excerpt"

        agent = Agent(ReadModel(), (read,))
        shared = SharedBudget(Budget(rounds=3, tool_calls=1))
        leader = AgentRun(
            agent, shared=shared, review=lambda _: Wait("confirm", "Read?", "v1")
        )
        allowed = frozenset({"read"})
        pool = WorkerPool(lambda: (1, 1))
        deps = {"research": (), "write": ("research",)}
        completed = {}
        started = []
        checkpoint = None

        def claim():
            return ready_tasks(deps, completed=completed.keys()), len(completed) == len(
                deps
            )

        async def work(name):
            nonlocal checkpoint
            async with pool.slot("owner"):
                started.append(name)
                if name == "write":
                    writer = leader.child(agent)
                    with self.assertRaises(ValueError):
                        writer.child(agent, allowed_tools=allowed)
                    return name, await writer.run(completed["research"])
                worker = leader.child(
                    agent, allowed_tools=allowed, checkpoint=checkpoint
                )
                if checkpoint:
                    return name, await worker.resume({checkpoint.waiting[0].id: True})
                result = await worker.run("research")
                checkpoint = worker.session.checkpoint
                return name, result

        def settle(results):
            for name, result in results:
                if result.reason == "waiting":
                    return False
                self.assertEqual(result.reason, "stop")
                completed[name] = result.text
            return True

        async def parent():
            # Only running members hold capacity. The supervisor waits outside.
            return await run_team(
                claim, work, settle, current=AsyncMock(return_value=True)
            )

        self.assertFalse(await asyncio.wait_for(parent(), 1))
        self.assertEqual(started, ["research"])
        self.assertEqual((shared.rounds, shared.calls), (1, 0))
        self.assertTrue(await asyncio.wait_for(parent(), 1))
        self.assertEqual(started, ["research", "research", "write"])
        self.assertEqual(completed["write"], "approved excerpt")
        self.assertEqual((shared.rounds, shared.calls), (3, 1))


class Members(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_delivery_and_partial_failure(self):
        seen, events, settled = {}, [], []
        allowed = True

        async def current():
            return allowed

        class Peer:
            async def complete(self, request):
                view = [m.text for m in request.messages]
                seen[view[-1]] = view
                if view[-1] == "B":
                    raise ModelError("PRIVATE-error")
                if view[-1] == "C":
                    await asyncio.Event().wait()
                return Reply("PRIVATE-vote")

        agent = Agent(Peer())
        sessions = {
            k: agent.session(scope=k, current=current, on_event=events.append)
            for k in "ABC"
        }
        with self.assertRaises(ValueError):
            Team({"a": sessions["A"], "b": sessions["A"]})
        team = Team(sessions)
        with self.assertRaises(TypeError):
            await team.tell("private", to="AB")
        await team.tell("public")
        await team.tell("pair", to=["A", "B"])
        await team.tell("PRIVATE-check", to=["A"])
        result = await team.collect(
            {k: k for k in "CAB"}, timeout=0.1, on_result=lambda k, r: settled.append(k)
        )
        self.assertEqual(list(result), list("CAB"))
        self.assertEqual(
            [r.reason for r in result.values()], ["timeout", "stop", "unavailable"]
        )
        self.assertCountEqual(settled, "CAB")
        self.assertEqual(seen["B"], ["public", "pair", "B"])
        self.assertEqual(seen["C"], ["public", "C"])
        self.assertNotIn("PRIVATE", repr((result, events)))
        self.assertTrue(all(not e.text for e in events))
        self.assertTrue(all(s._running is None for s in sessions.values()))
        team.leave("C")
        with self.assertRaises(KeyError):
            await team.tell("not delivered", to=["A", "C"])
        allowed = False
        with self.assertRaises(ModelError):
            await team.tell("revoked")
        self.assertEqual(sessions["A"].messages[-1].text, "PRIVATE-vote")

    async def test_leave_while_queued_and_cancel_drain(self):
        ready = asyncio.Event()
        model = AsyncMock()

        async def wait(req):
            ready.set()
            await asyncio.Event().wait()

        model.complete.side_effect = wait
        pool = WorkerPool(lambda: (1, 1))
        sessions = {k: Agent(model).session() for k in "ABC"}
        team = Team(sessions, pool=pool)
        task = asyncio.create_task(team.collect({"A": "a", "B": "b"}))
        await ready.wait()
        team.leave("B")
        team.leave("A")
        results = await task
        self.assertEqual([r.reason for r in results.values()], ["revoked", "revoked"])
        model.complete.assert_awaited_once()
        ready.clear()
        task = asyncio.create_task(team.collect({"C": "c"}))
        await ready.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(sessions["C"].messages)
        self.assertIsNone(sessions["C"]._running)

    async def test_access_ends_before_delivery_and_notice_history_is_bounded(self):
        allowed = True

        async def current():
            return allowed

        def event(e):
            nonlocal allowed
            if e.kind == "end":
                allowed = False

        model = AsyncMock()
        model.complete.return_value = Reply("private")
        session = Agent(model).session(history_chars=8, current=current, on_event=event)
        team = Team({"a": session})
        for _ in range(10):
            await team.tell("one note")
        self.assertLessEqual(sum(len(m.text) for m in session.messages), 8)
        observed = []
        results = await team.collect(
            {"a": "go"}, on_result=lambda k, r: observed.append(r)
        )
        self.assertEqual(results["a"].reason, "revoked")
        self.assertEqual(observed[0].text, "")

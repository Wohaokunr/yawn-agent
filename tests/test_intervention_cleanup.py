"""An acknowledged interruption must stop new work without cutting cleanup short."""

import asyncio
from unittest import IsolatedAsyncioTestCase

from yawn_agent import Agent, AgentRun, Budget, Reply, SessionGroup, SharedBudget


class InterventionCleanup(IsolatedAsyncioTestCase):
    async def test_duplicate_interrupt_does_not_cancel_provider_cleanup(self):
        for kind in ("cancel", "revoke"):
            for second in ("cancel", "revoke"):
                with self.subTest(kind=kind, second=second):
                    await self.check_cleanup(kind, second)

    async def check_cleanup(self, kind, other):
        entered, stopping, release, cleaned = [asyncio.Event() for _ in range(4)]

        class Waiting:
            async def complete(self, request):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopping.set()
                    await release.wait()
                    cleaned.set()
                return Reply("unexpected")

        run = Agent(Waiting()).session().turn()
        task = asyncio.create_task(run.run("wait"))
        await asyncio.wait_for(entered.wait(), 1)
        first = run.steer(kind=kind)
        await asyncio.wait_for(stopping.wait(), 1)
        second = run.steer(kind=other)
        release.set()
        await asyncio.wait_for(task, 1)
        if other == kind:
            self.assertIs(first, second)
        else:
            self.assertIsNot(first, second)
            self.assertEqual(run.result.reason, "revoked")
        self.assertTrue(cleaned.is_set())
        self.assertEqual(
            first.status,
            "processed" if other == kind or kind == "revoke" else "unconsumed",
        )
        self.assertEqual(
            second.status,
            "processed" if other == kind or other == "revoke" else "unconsumed",
        )

    async def test_child_rechecks_parent_before_delayed_transport(self):
        sent = []

        class Delayed:
            async def complete(self, request):
                parent.session.clear()
                if request.current is None or await request.current():
                    sent.append("transport")
                return Reply("late")

        agent = Agent(Delayed())
        parent = AgentRun(agent, shared=SharedBudget(Budget()))
        result = await parent.child(agent).run("go")
        self.assertEqual(result.reason, "revoked")
        self.assertFalse(sent)

    async def test_stream_exit_joins_a_provider_already_cleaning_up(self):
        for kind in ("cancel", "revoke"):
            with self.subTest(kind=kind):
                await self.stream_cleanup(kind)

    async def stream_cleanup(self, kind):
        stopping, cleaned = asyncio.Event(), asyncio.Event()

        class Live:
            async def complete(self, request):
                try:
                    await request.on_text("preview")
                    await asyncio.Event().wait()
                finally:
                    stopping.set()
                    await asyncio.sleep(0)
                    cleaned.set()

        session = Agent(Live()).session()
        run = session.turn()
        async with run.stream("go") as events:
            async for event in events:
                if event.kind == "text":
                    run.steer(kind=kind)
                    await stopping.wait()
                    break
        self.assertTrue(cleaned.is_set())
        self.assertFalse(session.busy or session.messages)
        self.assertEqual(
            run.result.reason, "cancelled" if kind == "cancel" else "revoked"
        )

    async def test_external_cancel_after_a_callback_requested_it(self):
        ready = asyncio.Event()
        received = []

        class Model:
            async def complete(self, request):
                received.append(run.steer(kind="cancel"))
                ready.set()
                await asyncio.Event().wait()

        run = Agent(Model()).session().turn()
        task = asyncio.create_task(run.run("go"))
        await ready.wait()
        self.assertIs(run.steer(kind="cancel"), received[0])
        done, _ = await asyncio.wait((task,), timeout=1)
        self.assertTrue(done)
        self.assertEqual(task.result().reason, "cancelled")

    async def test_deadline_and_group_stop_only_join_an_interrupted_worker(self):
        for timed in (True, False):
            with self.subTest(timed=timed):
                await self.check_owners(timed)

    async def check_owners(self, timed):
        ready, stopping, release, cleaned = (asyncio.Event() for _ in range(4))

        class Model:
            async def complete(self, request):
                ready.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopping.set()
                    await release.wait()
                    cleaned.set()

        session = Agent(
            Model(), budget=Budget(seconds=0.1 if timed else None)
        ).session()
        group = SessionGroup({"a": session})
        job = asyncio.create_task(group.collect({"a": "go"}))
        await asyncio.wait_for(ready.wait(), 1)
        group.leave("a")
        await asyncio.wait_for(stopping.wait(), 1)
        if not timed:
            job.cancel()
        await asyncio.sleep(0.15 if timed else 0)
        release.set()
        if timed:
            self.assertEqual((await job)["a"].reason, "revoked")
        else:
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertTrue(cleaned.is_set())
        self.assertFalse(session.busy)

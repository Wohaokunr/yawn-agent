"""An acknowledged interruption must stop new work without cutting cleanup short."""

import asyncio
from unittest import IsolatedAsyncioTestCase

from yawn_agent import Agent, AgentRun, Budget, Reply, SharedBudget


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

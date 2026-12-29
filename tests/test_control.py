import asyncio
import unittest
from unittest.mock import AsyncMock

from yawn_agent import Agent, Budget, Reply, ToolCall, ToolContext, tool


class Control(unittest.IsolatedAsyncioTestCase):
    async def test_inflight_write_is_retained_and_late_progress_is_suppressed(self):
        received, observers, delivered = [], [], []
        captured = []

        async def save(ctx: ToolContext):
            captured.append(ctx)
            for i in range(100):
                await ctx.progress(i, 100, "scan")
            delivered.append(ctx.operation_id)
            received.append(run.steer("change the target", kind="correct", scope="x"))
            await ctx.progress(100, 100, "scan")
            return "already saved"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=(ToolCall("a", "save", "{}"), ToolCall("b", "save", "{}"))
            ),
            Reply("saved the first, superseded the rest"),
        ]
        run = (
            Agent(model, [tool(save, writes=True)])
            .session(scope="x", on_event=observers.append)
            .turn()
        )
        result = await run.run("start")
        self.assertEqual([w.id for w in result.writes], delivered)
        self.assertEqual(result.dispatched, 1)
        self.assertEqual(await received[0].wait(), "processed")
        self.assertFalse(received[0].delivered)
        await run.mark_delivered(result)
        self.assertTrue(received[0].delivered)
        await captured[0].progress(100, 100, "late")
        events = [e for e in observers if e.kind == "progress"]
        self.assertEqual(len(events), 32)
        self.assertTrue(
            all(e.cancellable and e.total == 100 and e.status == "scan" for e in events)
        )
        self.assertNotIn("scan", str([m.text for m in run.session.messages]))

    async def test_queue_bound_last_round_and_duplicate_cancel(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def complete(request):
            started.set()
            await release.wait()
            return Reply("old answer")

        model = AsyncMock()
        model.complete.side_effect = complete
        run = Agent(model, budget=Budget(rounds=1)).session().turn()
        task = asyncio.create_task(run.run("start"))
        await started.wait()
        received = [run.steer("supplement") for _ in range(32)]
        with self.assertRaises(asyncio.QueueFull):
            run.steer("full")
        release.set()
        self.assertEqual((await task).reason, "budget")
        self.assertTrue(
            all(
                x == "unconsumed"
                for x in await asyncio.gather(*(r.wait() for r in received))
            )
        )
        started.clear()
        release.clear()
        run = Agent(model).session().turn()
        task = asyncio.create_task(run.run("next"))
        await started.wait()
        cancel = run.steer(kind="cancel")
        self.assertIs(cancel, run.steer(kind="cancel"))
        self.assertEqual((await task).reason, "cancelled")
        self.assertEqual(await cancel.wait(), "processed")

    async def test_correction_supersedes_stream_proposal_and_late_text(self):
        writes, receipts = [], []

        def save():
            writes.append(True)

        async def complete(request):
            if not receipts:
                receipts.append(run.steer("new goal", kind="correct"))
                await request.on_text("old answer")
                return Reply(tool_calls=(ToolCall("a", "save", "{}"),))
            self.assertEqual(receipts[0].status, "in_context")
            await request.on_text("updated")
            return Reply("updated")

        model = AsyncMock()
        model.complete.side_effect = complete
        run = Agent(model, [tool(save, writes=True)]).session().turn()
        async with run.stream("original") as feed:
            events = [e async for e in feed]
        self.assertEqual([e.text for e in events if e.kind == "text"], ["updated"])
        self.assertFalse(writes)
        self.assertEqual(await receipts[0].wait(), "processed")

import asyncio
import gc
import unittest
import weakref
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

    async def test_clear_while_verifying_delivery_expires_ack(self):
        async def current():
            if run.result:
                session.clear()
            return True

        receipts = []

        async def complete(request):
            if not receipts:
                receipts.append(run.steer("more"))
            return Reply("ok")

        model = AsyncMock()
        model.complete.side_effect = complete
        session = Agent(model).session(current=current)
        run = session.turn()
        result = await run.run("go")
        with self.assertRaises(ValueError):
            await run.mark_delivered(result)
        self.assertFalse(receipts[0].delivered)

    async def test_cached_request_and_tool_context_do_not_own_the_run(self):
        contexts = []

        def read(ctx: ToolContext):
            contexts.append(ctx)
            return "ok"

        def observe(event):
            pass

        ref = weakref.ref(observe)
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("x", "read", "{}"),)),
            Reply("ok"),
        ]
        run = Agent(model, [tool(read)]).session(on_event=observe).turn()
        async with run.stream("go") as events:
            async for _ in events:
                pass
        request = model.complete.await_args.args[0]
        await request.on_text("late")
        self.assertFalse(await contexts[0].current())
        del run, events, observe
        await asyncio.sleep(0)
        gc.collect()
        self.assertIsNone(ref())

    async def test_steering_at_queue_boundary_prevents_obsolete_request(self):
        for kind in ("pause", "correct", "cancel", "revoke"):
            await self.before_send(kind)

    async def before_send(self, kind):
        controls = []

        def observe(event):
            if event.kind == "start":
                run.steer("note")
            if event.kind == "model" and not controls:
                controls.append(
                    run.steer("changed" if kind == "correct" else "", kind=kind)
                )

        model = AsyncMock()
        model.complete.return_value = Reply("ok", attempts=1, tokens=7)
        session = Agent(model).session(on_event=observe)
        run = session.turn()
        result = await run.run("go")
        self.assertEqual(
            (result.run_id, result.rounds, result.attempts),
            (run.run_id, int(kind == "correct"), int(kind == "correct")),
        )
        self.assertEqual(model.complete.await_count, int(kind == "correct"))
        if kind == "correct":
            self.assertEqual(
                [m.text for m in model.complete.await_args.args[0].messages],
                ["go", "note", "changed"],
            )
        if kind == "pause":
            self.assertEqual(session.recovery, "resume")
            self.assertEqual(
                [m.text for m in session.checkpoint.history], ["go", "note"]
            )
        self.assertEqual(await controls[0].wait(), "processed")

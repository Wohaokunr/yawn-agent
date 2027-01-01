import asyncio
import unittest
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    ModelError,
    Reply,
    SharedBudget,
    ToolCall,
    Wait,
    tool,
)


class Flood:
    def __init__(self):
        self.busy = asyncio.Event()
        self.released = asyncio.Event()
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        try:
            self.busy.set()
            if request.on_text:
                for _ in range(500):
                    await request.on_text("x")
            return Reply("complete", tokens=2)
        finally:
            self.released.set()


class Streams(unittest.IsolatedAsyncioTestCase):
    async def test_text_callback_also_rechecks_after_backpressure(self):
        allowed = True
        model, direct = Flood(), []

        async def current():
            return allowed

        async def publish(text):
            direct.append(allowed)

        run = AgentRun(Agent(model), current=current, on_text=publish)
        async with run.stream("go") as feed:
            await model.busy.wait()
            assert run._stream and run._stream.full()
            allowed = False
            self.assertFalse([e async for e in feed if e.kind == "text"])
        self.assertTrue(direct and all(direct))

    async def test_slow_reader_preserves_terminal_and_does_not_rerun(self):
        model = Flood()
        run = Agent(model).session().turn()
        async with run.stream("start") as events:
            await model.busy.wait()
            assert run._stream
            self.assertLessEqual(run._stream.qsize(), 32)
            items = [event async for event in events]
        self.assertEqual(len([e for e in items if e.kind == "text"]), 500)
        self.assertEqual([e.kind for e in items[-3:]], ["model_done", "budget", "end"])
        self.assertEqual(items[-1].status, "stop")
        self.assertTrue(all(e.task_id == run.task_id for e in items))
        assert run.result
        self.assertEqual((run.result.tokens, model.calls), (2, 1))
        self.assertEqual(len(run.events), 1)

    async def test_early_exit_full_queue_and_broken_observer(self):
        model = Flood()

        def observer(event):
            raise ValueError

        session = Agent(model).session(on_event=observer)
        run = session.turn()

        async def read():
            async with run.stream("start"):
                await model.busy.wait()
                assert run._stream
                self.assertTrue(run._stream.full())

        await asyncio.wait_for(read(), 1)
        self.assertTrue(model.released.is_set())
        self.assertFalse(session.messages)
        assert run.result
        self.assertEqual(
            (run.result.reason, run.result.committed), ("cancelled", False)
        )
        self.assertEqual((await session.run("retry")).text, "complete")

    async def test_parent_can_close_before_reading_full_child_stream(self):
        flood = Flood()
        feeds = []

        @tool
        async def delegate():
            child = parent.child(Agent(flood))
            feeds.append(await streams.enter_async_context(child.stream("subtask")))
            await flood.busy.wait()
            return "queued"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("id", "delegate", "{}"),)),
            Reply("ok"),
        ]
        parent = (
            Agent(model, tools=[delegate]).session(shared=SharedBudget(Budget())).turn()
        )
        async with AsyncExitStack() as streams:
            task = asyncio.create_task(parent.run("parent"))
            done, _ = await asyncio.wait([task], timeout=1)
            self.assertTrue(done, "Parent is waiting for the child stream consumer")
            self.assertTrue(flood.released.is_set())
            self.assertEqual((await task).text, "ok")
            events = [e.kind async for e in feeds[0]]
            self.assertNotIn("text", events)
            self.assertEqual(events[-2:], ["cancelled", "end"])

    async def test_disconnecting_after_cancel_on_full_queue(self):
        model = Flood()
        session = Agent(model).session()
        run = session.turn()

        async def disconnect():
            async with run.stream("start"):
                await model.busy.wait()
                self.assertTrue(run._stream.full())
                run.steer(kind="cancel")
                await model.released.wait()

        await asyncio.wait_for(disconnect(), 1)
        self.assertEqual(run.result.reason, "cancelled")
        self.assertFalse(session.busy or session.messages)

    async def test_early_disconnect_after_write_preserves_receipt(self):
        effects = []

        def save():
            effects.append(1)
            return "saved"

        producer = Flood()
        model = AsyncMock()

        async def complete(request):
            if model.complete.await_count == 1:
                return Reply(tool_calls=(ToolCall("a", "save", "{}"),))
            return await producer.complete(request)

        model.complete.side_effect = complete
        session = Agent(model, [tool(save, writes=True)]).session()
        run = session.turn()
        async with run.stream("save") as events:
            async for event in events:
                if event.kind == "text":
                    break
        assert session.checkpoint
        self.assertEqual(len(session.checkpoint.writes), 1)
        self.assertTrue(producer.released.is_set())
        answer = await session.resume(inference_only=True)
        self.assertEqual((effects, answer.text, answer.rounds), ([1], "complete", 3))

    async def test_revoke_while_blocked_on_tool_or_final_event(self):
        for deltas in (24, 28):
            await self._block(deltas)

    async def _block(self, deltas):
        allowed = True
        ready = asyncio.Event()
        wrote = []

        def save():
            wrote.append(1)

        async def permit(call):
            ready.set()
            return allowed

        async def current():
            return allowed

        async def complete(request):
            for _ in range(deltas):
                await request.on_text("x")
            if deltas == 24:
                return Reply(tool_calls=(ToolCall("s", "save", "{}"),))
            ready.set()
            return Reply("sensitive")

        model = AsyncMock()
        model.complete.side_effect = complete
        run = (
            Agent(model, [tool(save, writes=True)])
            .session(permit=permit, current=current)
            .turn()
        )
        async with run.stream("start") as events:
            await asyncio.wait_for(ready.wait(), 1)
            assert run._stream and run._stream.full()
            allowed = False
            seen = [event async for event in events]
        self.assertEqual(seen[-1].status, "revoked")
        self.assertFalse([e for e in seen if e.kind in {"text", "progress"}])
        self.assertFalse(run.session.messages)
        self.assertFalse(wrote)

    async def test_streamed_approval_and_clear_during_review(self):
        effects = []

        def save():
            effects.append(1)
            return "ok"

        model = AsyncMock()
        calls = Reply(tool_calls=(ToolCall("a", "save", "{}"),))
        model.complete.side_effect = [calls, calls, Reply("done")]
        reset = True

        def review(_):
            if reset:
                session.clear()
            return Wait("confirm", "save?", "v1")

        session = Agent(model, [tool(save, writes=True)]).session(review=review)
        first = await session.run("private")
        self.assertEqual(first.reason, "revoked")
        self.assertIsNone(session.checkpoint)
        reset = False
        (approval,) = (await session.run("save")).waiting
        run = session.turn()
        async with run.stream(answers={approval.id: True}) as events:
            seen = [e async for e in events]
        self.assertEqual([seen[0].kind, seen[-1].kind], ["resumed", "end"])
        assert run.result
        self.assertEqual((run.result.text, effects), ("done", [1]))

    async def test_stream_failure_raised_after_end(self):
        model = AsyncMock()
        model.complete.side_effect = ModelError("offline")
        run = Agent(model).session().turn()
        seen = []
        with self.assertRaisesRegex(ModelError, "offline"):
            async with run.stream() as events:
                async for event in events:
                    seen.append(event.kind)
        self.assertEqual(seen[-2:], ["failed", "end"])
        model.complete.assert_awaited_once()

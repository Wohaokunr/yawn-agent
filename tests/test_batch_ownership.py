"""A changed directory or closed native grant applies within the active batch."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    ReadCache,
    Reply,
    RunPlan,
    ToolCall,
    ToolOutput,
    Wait,
    call_key,
    tool,
)


class BatchOwnership(IsolatedAsyncioTestCase):
    async def test_reselect_drops_prior_read_even_if_name_stays_visible(self):
        for kind, call_id in (("permission", "b"), ("tool_done", "a")):
            with self.subTest(kind=kind, call_id=call_id):
                await self.change_during(kind, call_id)

    async def change_during(self, kind, call_id):
        count = 0

        @tool
        def read():
            nonlocal count
            count += 1
            return str(count)

        def observe(event):
            if event.kind == kind and event.call_id == call_id:
                run.activate("extra")

        model = AsyncMock()
        calls = tuple(ToolCall(key, "read", "{}") for key in ("a", "b"))
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]
        run = Agent(model, [read]).session(on_event=observe).turn()
        run.reads = ReadCache(call_key, lambda _: "duplicate")
        result = await run.run("go")
        self.assertEqual((count, result.dispatched, result.reused), (2, 2, 0))
        self.assertEqual(model.complete.await_args.args[0].messages[-1].text, "2")

    async def test_closed_plan_does_not_replay_a_later_preflight_denial(self):
        rows = []
        calls = (ToolCall("a", "read", "{}"), ToolCall("b", "bad", "{}"))
        execute = AsyncMock(return_value=ToolOutput("first"))
        plan = RunPlan(
            complete=AsyncMock(side_effect=[Reply(tool_calls=calls), Reply("done")]),
            execute=execute,
            preflight=lambda item: (
                True if item.index == 0 else ToolOutput("declined", status="denied")
            ),
            replay=lambda reply, outputs: rows.append((reply.tool_calls, outputs)),
        )
        run = AgentRun(plan, stop_tools=lambda: execute.await_count > 0)
        result = await run.run()
        self.assertEqual(
            (result.reason, result.calls, result.dispatched), ("stop", 1, 1)
        )
        self.assertEqual(rows, [(calls[:1], ("first",))])

    async def test_stop_callback_cannot_revoke_then_dispatch(self):
        live = True
        reviewed = False
        effects = []

        async def permit(call):
            nonlocal reviewed
            reviewed = True
            return True

        async def current():
            return live

        def stop():
            nonlocal live
            if reviewed:
                live = False
            return False

        @tool(writes=True)
        def save():
            effects.append("saved")
            return "ok"

        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("a", "save", "{}"),))
        result = await AgentRun(
            Agent(model, [save]), permit=permit, current=current, stop_tools=stop
        ).run("go")
        self.assertEqual(
            (result.reason, result.dispatched, effects), ("revoked", 0, [])
        )

    async def test_external_write_invalidates_prior_reads(self):
        count = 0

        @tool
        def read():
            nonlocal count
            count += 1
            return str(count)

        @tool(writes=True)
        def save():
            raise AssertionError("The operation was already executed by the host")

        def review(item):
            if item.call.id == "a":
                return Wait("confirm", "Read?", "before")
            if item.call.id == "e":
                return Wait("external", "Result?", "write")
            return None

        model = AsyncMock()
        calls = (
            ToolCall("a", "read", "{}"),
            ToolCall("e", "save", "{}"),
            ToolCall("b", "read", "{}"),
        )
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]
        session = Agent(model, [read, save]).session(review=review)
        read_request, external = (await session.run("go")).waiting
        run = session.turn()
        run.reads = ReadCache(call_key, lambda _: "duplicate")
        result = await run.resume({read_request.id: True, external.id: "ok"})
        self.assertEqual((result.dispatched, result.reused, count), (2, 0, 2))
        self.assertEqual([w.id for w in result.writes], [external.id])
        self.assertEqual(model.complete.await_args.args[0].messages[-1].text, "2")

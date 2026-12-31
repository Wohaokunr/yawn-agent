import asyncio
import unittest
from typing import Annotated
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    ModelError,
    ReadCache,
    Reply,
    ToolCall,
    ToolContext,
    ToolLimits,
    ToolOutput,
    call_key,
    tool,
)


class FunctionTools(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_default_matches_recovered_write(self):
        values = []

        def save(count: Annotated[int, "Number of copies"] = 1):
            values.append(count)
            return {"copies": count}

        model = AsyncMock()
        initial = Reply(tool_calls=(ToolCall("a", "save", "{}"),))
        explicit = Reply(tool_calls=(ToolCall("b", "save", '{"count":1}'),))
        model.complete.side_effect = [
            initial,
            initial,
            ModelError("offline"),
            explicit,
            Reply("ok"),
        ]
        definition = tool(save, writes=True)
        agent = Agent(model, [definition])
        preview = await AgentRun(agent, dry_run=True).run("save")
        self.assertEqual(preview.planned, initial.tool_calls)
        self.assertEqual(preview.checks[0].arguments, {"count": 1})
        session = agent.session()
        with self.assertRaises(ModelError):
            await session.run("save")
        answer = await session.resume()
        self.assertEqual((values, answer.text), ([1], "ok"))
        props = definition.spec.parameters["properties"]
        assert isinstance(props, dict)
        self.assertEqual(
            props["count"]["description"],
            "Number of copies",
        )
        self.assertEqual(session.messages[2].text, '{"copies": 1}')

    async def test_ordered_unknown_last_position_verified_absent(self):
        log = []

        def save():
            log.append("save")
            if len(log) == 3:
                return ToolOutput("disconnected", status="interrupted")
            return "ok"

        @tool
        def inspect():
            log.append("inspect")
            return "ok"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=(
                    ToolCall("a", "save", "{}"),
                    ToolCall("b", "inspect", "{}"),
                    ToolCall("c", "save", "{}"),
                )
            ),
            Reply(tool_calls=(ToolCall("d", "save", "{}"),)),
            Reply(tool_calls=(ToolCall("e", "save", "{}"),)),
            Reply("done"),
        ]
        session = Agent(model, [inspect, tool(save, writes=True)]).session()
        result = await session.run("save twice")
        self.assertEqual(result.reason, "unknown")
        session.reconcile(result.writes[-1].id, outcome="not_executed")
        answer = await session.resume()
        self.assertEqual(
            [w.status for w in answer.writes], ["success", "not_executed", "success"]
        )
        self.assertEqual(log, ["save", "inspect", "save", "save"])

    async def test_context_is_injected_only_after_dispatch(self):
        ids = []

        def save(ctx: ToolContext):
            ids.append(ctx)
            return "ok"

        definition = tool(save, writes=True)
        self.assertEqual(definition.spec.parameters["properties"], {})
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("a", "save", '{"ctx":"spoof"}'),)),
            Reply(tool_calls=(ToolCall("b", "save", "{}"),)),
            Reply("ok"),
        ]
        session = Agent(model, [definition]).session()
        self.assertEqual((await session.run("inject")).reason, "invalid_calls")
        run = session.turn()
        answer = await run.run("save")
        self.assertEqual(
            ids, [ToolContext(answer.task_id, run.run_id, answer.writes[0].id)]
        )

    async def test_serial_failure_does_not_refund_dispatched_read(self):
        def save():
            return "saved"

        @tool
        def read():
            raise ConnectionError

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=(ToolCall("a", "save", "{}"), ToolCall("b", "read", "{}"))
            ),
            Reply("finished"),
        ]
        session = Agent(
            model, [tool(save, writes=True), read], Budget(tool_calls=2)
        ).session()
        with self.assertRaises(ConnectionError):
            await session.run("save")
        result = await session.resume()
        self.assertEqual((result.calls, result.text), (2, "finished"))
        self.assertFalse(model.complete.await_args.args[0].tools)

    async def test_refresh_and_retryable_polling_make_progress(self):
        calls = []

        @tool
        def poll(page: int, refresh: bool = False):
            calls.append(page)
            if page == 2:
                return ToolOutput("pending", status="failed", retryable=True)
            return ToolOutput("done", cacheable=not refresh)

        def key(name, args):
            return None if args.get("refresh") else call_key(name, args)

        replies = [
            Reply(tool_calls=(ToolCall(str(i), "poll", args),))
            for i, args in enumerate(
                [
                    '{"page":1}',
                    '{"page":1}',
                    '{"page":1,"refresh":true}',
                    '{"page":1}',
                    *(['{"page":2}'] * 3),
                    '{"page":3}',
                ]
            )
        ]
        model = AsyncMock()
        model.complete.side_effect = [*replies, Reply("finished")]
        run = AgentRun(
            Agent(model, [poll], Budget(rounds=10)),
            reads=ReadCache(key, lambda _: "seen"),
        )
        self.assertEqual((await run.run()).text, "finished")
        self.assertEqual(calls, [1, 1, 1, 2, 2, 2, 3])

    async def test_read_concurrency_is_limited_and_replay_ordered(self):
        current = peak = 0

        async def read(n: int):
            nonlocal current, peak
            current += 1
            peak = max(current, peak)
            await asyncio.sleep(0)
            current -= 1
            return n

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=tuple(
                    ToolCall(str(i), "read", f'{{"n":{i}}}') for i in range(7)
                )
            ),
            Reply("ok"),
        ]
        session = Agent(
            model,
            [tool(read, parallel_safe=True)],
            Budget(batch=ToolLimits(parallel=2)),
        ).session()
        await session.run("go")
        self.assertEqual(peak, 2)
        self.assertEqual(
            [m.text for m in session.messages if m.role == "tool"], list("0123456")
        )

    async def test_ordered_failure_streak_is_independent_of_read_completion_order(self):
        for width in (1, 2):
            with self.subTest(width=width):
                await self.check_streak(width)

    async def check_streak(self, width):
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=tuple(ToolCall(f"{i}_{k}", "read", "{}") for k in range(2))
            )
            for i in range(2)
        ] + [Reply("done")]

        async def read():
            await asyncio.sleep(0)
            return ToolOutput("failed", status="failed")

        session = Agent(
            model,
            [tool(read, parallel_safe=True)],
            Budget(batch=ToolLimits(parallel=width)),
        ).session()
        result = await session.run("go")
        self.assertEqual(
            (result.rounds, result.dispatched), (3, 3 if width == 1 else 4)
        )
        rows = [m.text for m in session.messages if m.role == "tool"]
        self.assertEqual(
            [i for i, text in enumerate(rows) if "Same outcome" in text], [1]
        )
        self.assertFalse(model.complete.await_args.args[0].tools)

    async def test_parallel_stop_classification_preserves_all_started_reads(self):
        model = AsyncMock()
        model.complete.return_value = Reply(
            tool_calls=tuple(ToolCall(str(i), "read", f'{{"i":{i}}}') for i in range(2))
        )

        async def read(i: int):
            if not i:
                await asyncio.sleep(0)
                return ToolOutput("partial", status="interrupted")
            return "ok"

        result = (
            await Agent(model, [tool(read, parallel_safe=True)]).session().run("go")
        )
        self.assertEqual((result.reason, result.dispatched), ("interrupted", 2))

    async def test_approval_reference_is_independent_of_storage(self):
        from yawn_agent import Wait

        def save():
            return "saved"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("s", "save", "{}"),)),
            Reply("ok"),
        ] * 2
        agent = Agent(
            model, [tool(save, confirm=lambda _: Wait("confirm", "save?", "file@v3"))]
        )
        for persist in (None, [].append):
            session = agent.session(persist=persist)
            (pending,) = (await session.run("go")).waiting
            result = await session.resume({pending.id: True})
            self.assertEqual(result.writes[0].reference, "file@v3")

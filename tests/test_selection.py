import asyncio
import json
import threading
import time
import unittest
from unittest.mock import AsyncMock

from yawn_agent import Agent, AgentRun, Reply, ToolCall, Wait, tool


class ThreadLimits(unittest.TestCase):
    def test_contended_tool_reused_on_a_new_loop(self):
        @tool(thread_limit=1, parallel_safe=True)
        def read(value: int):
            return str(value)

        calls = tuple(
            ToolCall(str(i), "read", json.dumps({"value": i})) for i in range(2)
        )
        model = AsyncMock()
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("ok")] * 2
        agent = Agent(model, [read])
        for _ in range(2):
            result = asyncio.run(agent.run("go"))
            self.assertEqual((result.text, result.dispatched), ("ok", 2))


class Directory(unittest.IsolatedAsyncioTestCase):
    async def test_stale_tool_selection_rejected_before_claim(self):
        @tool
        def read():
            self.fail()

        model = AsyncMock()
        model.complete.return_value = Reply("done")
        session = Agent(model, [read]).session()
        run = session.turn()
        run.allowed_tools = frozenset()
        with self.assertRaisesRegex(ValueError, "selection"):
            await run.run("go")
        model.complete.assert_not_awaited()
        self.assertEqual(session.recovery, "none")

    async def test_closing_read_group_preserves_its_protected_binding(self):
        @tool(group="report", version="1")
        def read():
            return "evidence"

        @tool(confirm=lambda _: Wait("confirm", "save?", "1"))
        def save():
            self.fail()

        model = AsyncMock()
        calls = tuple(ToolCall(n, n, "{}") for n in ("read", "save"))
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]

        def observe(event):
            if event.kind == "tool_done":
                run.activate()

        session = Agent(model, [read, save]).session(on_event=observe)
        run = session.turn()
        run.activate("report")
        (pending,) = (await run.run("go")).waiting
        self.assertEqual((await session.resume({pending.id: False})).text, "done")

    async def test_selection_and_bound(self):
        def entry(i):
            def lookup(key: str):
                """Find the authorized record."""
                return key

            lookup.__name__ = f"lookup_{i:03}"
            return tool(lookup, group=f"set{i // 10}")

        tools = [entry(i) for i in range(200)]
        model = AsyncMock()
        model.complete.return_value = Reply("ok")
        agent = Agent(model, tools)
        run = agent.session(
            allowed_tools=frozenset(t.spec.name for t in tools[:-1])
        ).turn()
        self.assertEqual(len(run.discover(query="find")), 10)
        self.assertFalse(run.discover(query="199"))
        self.assertEqual(run.discover("set5", limit=1), (tools[50].spec,))
        run.activate(names=("lookup_055", "lookup_199"))
        await run.run("test")
        actual = model.complete.await_args.args[0].tools
        self.assertEqual(actual, (tools[55].spec,))

        def size(specs):
            return len(
                json.dumps(
                    [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                        for t in specs
                    ]
                ).encode()
            )

        total = size(t.spec for t in tools)
        print("directory_bytes", total, size(actual))
        self.assertLess(size(actual), total / 100)

    async def test_tool_owned_confirmation_rechecks_target_and_selection(self):
        changes = []
        version = "v1"

        def move(name: str = "a"):
            changes.append(name)

        def approval(item):
            return Wait(
                "confirm", f"Move {item.arguments['name']} to archive?", version
            )

        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("a", "move", "{}"),))
        session = Agent(model, [tool(move, confirm=approval, group="files")]).session(
            scope="a"
        )
        run = session.turn()
        run.activate(names=("move",))
        (request,) = (await run.run("go")).waiting
        self.assertIn("Move a", request.wait.prompt)
        version = "v2"
        with self.assertRaises(ValueError):
            await session.resume({request.id: True})
        resumed = session.turn()
        resumed.activate(names=("move",))
        self.assertEqual((await resumed.resume({request.id: True})).reason, "revoked")
        self.assertFalse(changes)

    async def test_offload_joins_on_cancel_and_holds_capacity(self):
        started, release = threading.Event(), threading.Event()
        effects = []

        def write():
            started.set()
            release.wait(2)
            effects.append("write")
            return "ok"

        definition = tool(write, writes=True, thread_limit=1)
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("x", "write", "{}"),))
        ] * 2
        agent = Agent(model, [definition])
        one = agent.session()
        task = asyncio.create_task(one.run("a"))
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        task.cancel()
        two = asyncio.create_task(agent.session().run("b"))
        await asyncio.sleep(0.01)
        self.assertFalse(task.done())
        self.assertFalse(effects)
        two.cancel()
        release.set()
        await asyncio.gather(task, two, return_exceptions=True)
        self.assertTrue(one.uncertain)
        self.assertEqual(effects, ["write"])
        assert definition._slots is not None
        self.assertFalse(definition._slots._active)
        self.assertFalse(definition._slots._waiting)

    async def test_heartbeat(self):
        async def probe(limit):
            ticks = 0

            def wait():
                time.sleep(0.06)
                return "done"

            model = AsyncMock()
            model.complete.side_effect = [
                Reply(tool_calls=(ToolCall("a", "wait", "{}"),)),
                Reply("ok"),
            ]
            agent = Agent(model, [tool(wait, thread_limit=limit)])
            run = AgentRun(agent)
            task = asyncio.create_task(run.run("x"))
            while not task.done():
                await asyncio.sleep(0.005)
                ticks += 1
            self.assertEqual((await task).text, "ok")
            return ticks

        print("heartbeat_ticks", await probe(None), await probe(1))

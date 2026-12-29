import unittest
from typing import Literal
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Message,
    Reply,
    RunPlan,
    ToolCall,
    tool,
)


class Model:
    def __init__(self, *responses):
        self.requests = []
        self.responses = iter(responses)

    async def complete(self, request):
        self.requests.append(request)
        return next(self.responses)


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_preview_reuses_whole_batch_schema_and_preserves_intent(self):
        @tool
        def count(n: int):
            raise AssertionError

        calls = (
            ToolCall("a", "count", '{"n":2}'),
            ToolCall("b", "count", '{"n":false}'),
        )
        reply = Reply(tool_calls=calls, tokens=4)
        agent = Agent(Model(reply, reply), (count,))
        permit = AsyncMock()
        dry = await AgentRun(agent, permit=permit, dry_run=True).run()
        live = await AgentRun(agent, permit=permit).run()
        self.assertEqual((dry.reason, live.reason), ("invalid_calls", "invalid_calls"))
        self.assertEqual(dry.planned, calls)
        self.assertEqual(
            [c.reason for c in dry.checks], ["batch_rejected", "invalid_args"]
        )
        self.assertEqual((dry.checks[1].schema, dry.tokens), ("invalid", 4))
        permit.assert_not_called()

    async def test_normalized_values_are_dispatched_once(self):
        call = ToolCall("id", "load", '{"n":"1"}')
        seen = []

        def normalize(item):
            seen.append(item.arguments)
            return {"n": int(item.arguments["n"])}

        async def execute(item):
            from yawn_agent import ToolOutput

            self.assertEqual(
                (item.raw_arguments, item.arguments), ({"n": "1"}, {"n": 1})
            )
            return ToolOutput("ok")

        model = Model(
            Reply(tool_calls=(call,)), Reply(tool_calls=(call,)), Reply("done")
        )
        plan = RunPlan(
            complete=model.complete,
            preflight=normalize,
            execute=execute,
            replay=lambda *_: None,
        )
        preview = await AgentRun(plan, dry_run=True).run()
        self.assertEqual(preview.checks[0].permission, "unchecked")
        self.assertEqual(preview.checks[0].arguments, {"n": 1})
        self.assertTrue(preview.checks[0].ready)
        self.assertEqual((await AgentRun(plan).run()).text, "done")
        self.assertEqual(len(seen), 2)

    async def test_discovery_and_projection(self):
        def read(path: Literal["a", "b"], size: int = 1):
            """Read a workspace file."""
            return path * size

        definition = tool(read, group="files").restrict(path=["a"])
        with self.assertRaises(ValueError):
            definition.restrict(path=["b"])
        request = Reply(tool_calls=(ToolCall("id", "read", '{"path":"a"}'),), tokens=2)
        model = Model(request, request, Reply("ok", tokens=3))
        agent = Agent(
            model,
            (definition,),
            Budget(tokens=10, max_output_tokens=4),
            instructions="rules",
            context=AsyncMock(return_value=(Message("user", "context"),)),
            project=lambda item, result: "public " + result.content,
        )
        run = AgentRun(agent)
        self.assertEqual(run.discover("files"), (definition.spec,))
        self.assertEqual((await run.run()).reason, "invalid_calls")
        result = await AgentRun(agent, active_groups=frozenset({"files"})).run("read")
        self.assertEqual((result.text, result.tokens), ("ok", 5))
        last = model.requests[-1]
        self.assertEqual(last.max_output_tokens, 4)
        self.assertEqual(
            [m.text for m in last.messages],
            ["rules", "read", "", "public a", "context"],
        )
        self.assertEqual(last.tools[0].parameters["required"], ["path"])
        self.assertEqual(last.tools[0].description, "Read a workspace file.")

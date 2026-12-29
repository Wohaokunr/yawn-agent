import asyncio
import unittest
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Budget,
    Message,
    Reply,
    Tool,
    ToolCall,
    ToolLimits,
    ToolSpec,
    decode_arguments,
)


def definition(handler, name="write"):
    spec = ToolSpec(
        name,
        "save report",
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["steps"],
            "properties": {
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "integer", "minimum": 0, "maximum": 3},
                }
            },
        },
    )
    return Tool(spec, handler)


CALL = ToolCall("a", "write", '{"steps":[1]}')


class Script:
    def __init__(self, *replies):
        self.responses = iter(replies)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return next(self.responses)


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_validate_whole_batch_against_original_schema(self):
        handler = AsyncMock(return_value="ok")
        tool = definition(handler)
        tool.spec.parameters["properties"]["steps"].clear()
        for invalid in [
            '{"steps":[true]}',
            '{"steps":[4]}',
            '{"steps":[]}',
            "{}",
            '{"steps":[0],"admin":true}',
            '{"steps":[1],"steps":[2]}',
            '{"steps":[1e999]}',
        ]:
            batch = (CALL, ToolCall("b", "write", invalid))
            model = Script(Reply(tool_calls=batch))
            session = AgentSession()
            result = await AgentRun(Agent(model, (tool,)), session).run("save")
            self.assertEqual(result.reason, "invalid_calls")
            self.assertEqual(session.messages, [])
        handler.assert_not_called()
        self.assertIsNone(decode_arguments('{"x":1e999}'))
        with self.assertRaisesRegex(ValueError, "Unsupported schema"):
            Tool(ToolSpec("bad", "bad", {"$ref": "other"}), handler)

    async def test_hidden_tool_cannot_be_invoked(self):
        handler = AsyncMock(return_value="ok")
        model = Script(Reply(tool_calls=(CALL,)))
        agent = Agent(model, (definition(handler), definition(handler, "read")))
        result = await AgentRun(
            agent, AgentSession(), allowed_tools=frozenset({"read"})
        ).run("query")
        self.assertEqual([s.name for s in model.requests[0].tools], ["read"])
        self.assertEqual(result.reason, "invalid_calls")
        handler.assert_not_called()

    async def test_revoked_during_tool_stops_batch_and_discards_pending_history(self):
        allowed = True

        async def current():
            return allowed

        async def execute(args):
            nonlocal allowed
            allowed = False
            return "confidential"

        handler = AsyncMock(side_effect=execute)
        model = Script(
            Reply(tool_calls=(CALL, ToolCall("b", CALL.name, CALL.arguments)))
        )
        session = AgentSession([Message("system", "context")])
        result = await AgentRun(
            Agent(model, (definition(handler),)), session, current=current
        ).run("go")
        handler.assert_awaited_once()
        self.assertEqual(result.reason, "revoked")
        self.assertEqual(len(session.messages), 1)
        self.assertEqual(len(model.requests), 1)

    async def test_accounting_and_private_continuations(self):
        handler = AsyncMock(return_value="ok")
        private = object()
        model = Script(
            Reply(tool_calls=(CALL,), tokens=3, continuation=private),
            Reply("saved", tokens=5),
        )
        agent = Agent(model, (definition(handler),), Budget(tokens=8, tool_calls=1))
        session = AgentSession()
        result = await AgentRun(agent, session).run("save")
        self.assertEqual((result.text, result.rounds, result.tokens), ("saved", 2, 8))
        self.assertIs(model.requests[-1].messages[-2].continuation, private)
        self.assertTrue(all(m.continuation is None for m in session.messages))
        self.assertEqual(model.requests[-1].remaining_tokens, 5)
        self.assertFalse(model.requests[-1].tools)

    async def test_exhaustion_empty_and_invalid_usage_never_commit(self):
        for reply, reason in [
            (Reply("   ", tokens=1), "empty"),
            (Reply("reply", tokens=True), "usage_missing"),
            (Reply("limit", tokens=6), "budget"),
            (Reply(tool_calls=(CALL,), tokens=2), "budget"),
        ]:
            session = AgentSession()
            agent = Agent(Script(reply), budget=Budget(tokens=4, tool_calls=0))
            result = await AgentRun(agent, session).run("go")
            self.assertEqual(result.reason, reason)
            self.assertEqual(result.exhausted, reason == "budget")
            self.assertFalse(session.messages)
        with self.assertRaises(ValueError):
            Budget(seconds=float("nan"))
        with self.assertRaises(ValueError):
            ToolLimits(calls=-1)

    async def test_timeout_releases_busy_session(self):
        entered = asyncio.Event()

        class Block:
            async def complete(self, request):
                entered.set()
                await asyncio.Event().wait()

        session = AgentSession()
        agent = Agent(Block(), budget=Budget(seconds=0.1))
        task = asyncio.create_task(AgentRun(agent, session).run("block"))
        await entered.wait()
        with self.assertRaises(RuntimeError):
            await AgentRun(agent, session).run("racing")
        with self.assertRaises(asyncio.TimeoutError):
            await task
        result = await AgentRun(Agent(Script(Reply("recovered"))), session).run("retry")
        self.assertEqual(result.text, "recovered")

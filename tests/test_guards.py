import asyncio
import unittest
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    ArgumentError,
    Budget,
    Message,
    Reply,
    Tool,
    ToolCall,
    ToolLimits,
    ToolSpec,
    decode_arguments,
    normalize_arguments,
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
    def test_strict_and_prepared_arguments_share_nested_constraints(self):
        values = {"type": "array", "items": {"type": "number", "minimum": 0}}
        props = {"values": values, "option": {"enum": [1]}, "note": {"type": "string"}}
        spec = ToolSpec("test", "", {"properties": props, "required": ["values"]})
        tool = Tool(spec, AsyncMock())
        self.assertTrue(tool.accepts({"values": [1], "extra": 2}))
        self.assertFalse(tool.accepts({"values": ["1"]}))

        def normalize(args):
            def convert(value, schema, field):
                return float(value) if schema.get("type") == "number" else value

            return normalize_arguments("test", props, ["values"], args, convert=convert)

        raw = {"values": ["1"], "note": None}
        self.assertEqual(normalize(raw), {"values": [1.0]})
        self.assertEqual(raw, {"values": ["1"], "note": None})
        for bad in (
            {"values": [float("nan")]},
            {"values": [-1]},
            {"values": [], "option": True},
            {"values": None},
        ):
            self.assertFalse(tool.accepts(bad))
            with self.assertRaises(ArgumentError):
                normalize(bad)
        with self.assertRaises(ArgumentError) as error:
            normalize({"values": [-2]})
        self.assertEqual(
            (error.exception.field, error.exception.rule), ("values[0]", "minimum")
        )
        with self.assertRaises(ArgumentError):
            normalize({"values": [], "extra": None})

    async def test_preview_returns_intent_without_executing_or_committing(self):
        handler, permit, publish = AsyncMock(), AsyncMock(), AsyncMock()
        model = Script(Reply("proposed", (CALL,), tokens=3), Reply("text"))
        session = AgentSession([Message("system", "context")])
        agent = Agent(model, (definition(handler),), Budget(rounds=1))
        run = AgentRun(agent, session, dry_run=True, permit=permit, on_text=publish)
        result = await run.run("preview")
        self.assertEqual(
            (result.reason, result.planned, result.tokens), ("planned", (CALL,), 3)
        )
        self.assertEqual([e.kind for e in run.events], ["model", "planned"])
        self.assertTrue(model.requests[0].tools)
        self.assertIsNone(model.requests[0].on_text)
        self.assertFalse(run.calls)
        handler.assert_not_awaited()
        permit.assert_not_awaited()
        text = await AgentRun(agent, session, dry_run=True).run("another")
        self.assertEqual(text.text, "text")
        self.assertEqual(session.messages, [Message("system", "context")])

    async def test_validate_whole_batch_against_original_schema(self):
        handler = AsyncMock(return_value="ok")
        tool = definition(handler)
        properties = tool.spec.parameters["properties"]
        assert isinstance(properties, dict)
        properties["steps"].clear()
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
        self.assertFalse(session.messages)
        self.assertEqual(len(model.requests), 1)
        # A captured request must stay expired even when the host grants access again.
        allowed = True
        self.assertFalse(await model.requests[0].current())

    async def test_final_commit_rechecks_after_timed_join_or_validation(self):
        from dataclasses import dataclass

        from yawn_agent import Structured

        @dataclass
        class Vote:
            vote: int

        async def current():
            return allowed

        def revoke(*_):
            nonlocal allowed
            allowed = False
            return True

        class Answer:
            async def complete(self, request):
                if timed:
                    asyncio.get_running_loop().call_soon(revoke)
                return Reply('{"vote":5}')

        for timed in (False, True):
            allowed = True
            agent = Agent(Answer(), budget=Budget(seconds=5 if timed else None))
            session = agent.session(current=current)
            output = Structured(Vote, None if timed else revoke)
            result = await session.run("vote", output=output)
            self.assertEqual(result.reason, "revoked")
            self.assertEqual(session.messages, [])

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
                return await asyncio.Future[Reply]()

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

    async def test_parallel_reads_keep_order_and_cancel_siblings(self):
        completed = asyncio.Event()

        async def read(args):
            if args["steps"] == [1]:
                await completed.wait()
                return "first"
            completed.set()
            return "second"

        tool = Tool(definition(read, "read").spec, read, parallel_safe=True)
        calls = (
            ToolCall("a", "read", '{"steps":[1]}'),
            ToolCall("b", "read", '{"steps":[2]}'),
        )
        model = Script(Reply(tool_calls=calls), Reply("done"))
        result = await AgentRun(Agent(model, (tool,), Budget(seconds=1))).run("query")
        self.assertEqual(result.text, "done")
        self.assertEqual(
            [(m.call_id, m.text) for m in model.requests[-1].messages[-2:]],
            [("a", "first"), ("b", "second")],
        )

        cancelled = asyncio.Event()

        async def fail(args):
            if args["steps"] == [2]:
                raise ValueError
            try:
                return await asyncio.Future[str]()
            finally:
                cancelled.set()

        session = AgentSession()
        agent = Agent(
            Script(Reply(tool_calls=calls)),
            (Tool(tool.spec, fail, parallel_safe=True),),
            Budget(seconds=1),
        )
        with self.assertRaises(ValueError):
            await AgentRun(agent, session).run("query")
        self.assertTrue(cancelled.is_set())
        self.assertEqual(session.messages, [])

    async def test_session_retains_only_successful_turns_when_requested(self):
        session = AgentSession(retain_continuations=True)
        token, final = object(), object()
        model = Script(
            Reply(tool_calls=(CALL,), continuation=token),
            Reply("ok", continuation=final),
            Reply("partial", finish="length", continuation=object()),
        )
        handler = AsyncMock(return_value="success")
        agent = Agent(model, (definition(handler),))
        await AgentRun(agent, session).run("first")
        self.assertIs(session.messages[1].continuation, token)
        self.assertIs(session.messages[-1].continuation, final)
        self.assertEqual(
            (await AgentRun(agent, session).run("second")).reason, "length"
        )
        handler.assert_awaited_once()
        self.assertEqual(session.messages[-1].text, "ok")

    async def test_steer_while_checking_commit_obeys_remaining_budget(self):
        for allowance in (5, 6):
            await self._commit_correction(allowance)

    async def _commit_correction(self, allowance):
        model = Script(Reply("stale", tokens=5), Reply("updated", tokens=1))
        authorized = False

        def regenerate(text):
            nonlocal authorized
            authorized = True
            return False

        async def current():
            if authorized and not receipts:
                receipts.append(run.steer("change", kind="correct"))
            return True

        receipts = []
        run = AgentRun(
            Agent(model, budget=Budget(tokens=allowance)),
            current=current,
            regenerate=regenerate,
        )
        result = await run.run("question")
        self.assertEqual(result.tokens, allowance)
        self.assertEqual(result.text, "updated" if allowance == 6 else "")
        self.assertEqual(
            receipts[0].status, "processed" if allowance == 6 else "unconsumed"
        )
        self.assertEqual(len(model.requests), allowance - 4)

    async def test_late_authorization_cannot_publish(self):
        ready = False

        def regenerate(text):
            nonlocal ready
            ready = True
            return False

        async def current():
            if ready:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass
            return True

        run = AgentRun(
            Agent(Script(Reply("late", tokens=2)), budget=Budget(seconds=0.05)),
            current=current,
            regenerate=regenerate,
        )
        with self.assertRaises(asyncio.TimeoutError):
            await run.run("question")
        assert run.result
        self.assertEqual((run.result.tokens, run.result.phase), (2, "authorization"))
        self.assertFalse(run.session.messages)

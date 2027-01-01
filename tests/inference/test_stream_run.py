import unittest
from types import SimpleNamespace

from yawn_inference import Client, Delta, Endpoint, Request

from yawn_agent import Agent, AgentRun, Message, ModelRequest, SessionState, ToolCall
from yawn_agent.integrations.inference import InferenceModel, provider_reply, translate


class Stream(Client):
    def __init__(self):
        super().__init__({})
        self.closed = False

    async def stream(self, request: Request, *, route: str = "default"):
        try:
            yield Delta(text="hello")
            yield Delta(text=" world")
            yield Delta(finish="stop")
            yield Delta(usage={"total_tokens": 7})
        finally:
            self.closed = True


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepared_endpoint_uses_the_original_transcript(self):
        from unittest.mock import AsyncMock

        message = SimpleNamespace(content="done")
        choice = SimpleNamespace(message=message, finish_reason="stop")
        create = AsyncMock(
            return_value=SimpleNamespace(choices=[choice], usage={"total_tokens": 11})
        )
        sdk = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        prompt = {"role": "user", "content": "read"}
        model = InferenceModel(Endpoint(sdk, "m", 2))

        async def complete(step):
            result = await model.complete(
                Request((prompt,), max_tokens=step.remaining_tokens)
            )
            self.assertIs(provider_reply(result), result)
            return result

        from yawn_agent import Budget, RunPlan

        run = AgentRun(RunPlan(complete=complete, budget=Budget(rounds=1, tokens=15)))
        result = await run.run()
        self.assertEqual((result.text, result.tokens), ("done", 11))
        assert create.await_args is not None
        self.assertIs(create.await_args.kwargs["messages"][0], prompt)
        self.assertEqual(create.await_args.kwargs["max_tokens"], 15)

    async def test_revoked_during_retry_does_not_resend_prompt(self):
        from unittest.mock import AsyncMock, patch

        from yawn_inference import Completion, InferenceError, Route

        send = AsyncMock(side_effect=[InferenceError("server"), Completion("late")])

        async def current():
            return not send.await_count

        class Transport:
            complete = send

        session = SessionState()
        async with Client(
            {"default": Route("m", "https://example.invalid", "key")},
            transport=Transport(),
            retries=1,
        ) as client:
            run = AgentRun(Agent(InferenceModel(client)), session, current=current)
            with patch("yawn_inference.client.asyncio.sleep", new_callable=AsyncMock):
                result = await run.run("private")

        send.assert_awaited_once()
        self.assertEqual(result.reason, "revoked")
        self.assertFalse(session.messages)

    async def test_incremental_text_and_usage(self):
        client = Stream()
        seen = []

        async def record(text):
            seen.append(text)

        run = AgentRun(Agent(InferenceModel(client)), SessionState(), on_text=record)
        result = await run.run("hello")
        self.assertEqual(seen, ["hello", " world"])
        self.assertEqual((result.text, result.tokens), ("hello world", 7))
        self.assertTrue(client.closed)

    async def test_revocation_closes_stream_and_discards_result(self):
        client = Stream()
        seen = []

        async def record(text):
            seen.append(text)

        async def current():
            return not seen

        session = SessionState()
        run = AgentRun(
            Agent(InferenceModel(client)), session, current=current, on_text=record
        )
        result = await run.run("hello")
        self.assertEqual(seen, ["hello"])
        self.assertTrue(client.closed)
        self.assertEqual(result.reason, "revoked")
        self.assertFalse(session.messages)

    def test_reasoning_replay_is_opt_in(self):
        message = Message(
            "assistant",
            "",
            calls=(ToolCall("a", "f", "{}"),),
            continuation=SimpleNamespace(reasoning_content="private"),
        )
        request = ModelRequest((message,))
        self.assertNotIn("reasoning_content", translate(request).messages[0])
        self.assertEqual(
            translate(request, include_reasoning=True).messages[0]["reasoning_content"],
            "private",
        )

    async def test_scoped_replay_across_tool_and_text_turns(self):
        from unittest.mock import AsyncMock

        from yawn_agent import Tool, ToolSpec

        def response(text, reasoning, calls=()):
            msg = SimpleNamespace(
                content=text, reasoning_content=reasoning, tool_calls=calls
            )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=msg, finish_reason="tool_calls" if calls else "stop"
                    )
                ]
            )

        fn = SimpleNamespace(name="read", arguments="{}")
        create = AsyncMock(
            side_effect=[
                response(None, "opaque-one", [SimpleNamespace(id="id", function=fn)]),
                response("result", "opaque-two"),
                response("next", "opaque-three"),
            ]
        )
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
            base_url="https://api.deepseek.com",
        )
        model = InferenceModel(Endpoint(client, "deepseek-flash", 3))
        tool = Tool(
            ToolSpec("read", "read", {"type": "object"}), AsyncMock(return_value="ok")
        )
        agent = Agent(model, (tool,))
        session = SessionState(retain_continuations=True)
        await AgentRun(agent, session).run("query")
        await AgentRun(agent, session).run("more")
        assert create.await_args is not None
        sent = create.await_args.kwargs["messages"]
        self.assertEqual(
            [m.get("reasoning_content") for m in sent if m["role"] == "assistant"],
            ["opaque-one", "opaque-two"],
        )
        self.assertNotIn("opaque", repr(session.messages))
        self.assertNotIn(
            "opaque", repr(translate(ModelRequest(tuple(session.messages))).messages)
        )

import unittest
from types import SimpleNamespace

from yawn_agent import Agent, AgentRun, AgentSession, Message, ModelRequest, ToolCall
from yawn_inference import Delta, Endpoint, Request

from yawn_agent_inference import InferenceModel, provider_reply, translate


class Stream:
    closed = False

    async def stream(self, request, *, route):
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
        self.assertIs(create.await_args.kwargs["messages"][0], prompt)
        self.assertEqual(create.await_args.kwargs["max_tokens"], 15)

    async def test_incremental_text_and_usage(self):
        client = Stream()
        seen = []

        async def record(text):
            seen.append(text)

        run = AgentRun(Agent(InferenceModel(client)), AgentSession(), on_text=record)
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

        session = AgentSession()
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

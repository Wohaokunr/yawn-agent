import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from yawn_inference import (
    Client,
    Completion,
    Endpoint,
    InferenceError,
    Invocation,
    Request,
    Route,
)

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Media,
    Message,
    ModelError,
    ModelRequest,
    SharedBudget,
    tool,
)
from yawn_agent.integrations.inference import InferenceModel


class RecoveryUsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_dispatch_rejection_preserves_shared_tokens(self):
        shared = SharedBudget(Budget(tokens=10))

        class Transport:
            complete = AsyncMock(
                return_value=Completion("ok", usage={"total_tokens": 3})
            )

        route = Route("m", "https://example.invalid", "k")
        async with Client({"default": route}, transport=Transport()) as client:
            model = InferenceModel(client)
            with self.assertRaisesRegex(ModelError, "empty_media") as invalid:
                await model.complete(
                    ModelRequest((Message("user", "", (Media("image", ""),)),))
                )
            self.assertEqual(
                (invalid.exception.attempts, invalid.exception.tokens), (0, 0)
            )
            run = AgentRun(
                Agent(InferenceModel(client, route="missing")), shared=shared
            )
            with self.assertRaisesRegex(ModelError, "no_route") as missing:
                await run.run("bad")
            error = missing.exception
            self.assertEqual(
                (error.attempts, error.tokens, error.input_tokens, error.output_tokens),
                (0, 0, 0, 0),
            )
            self.assertEqual((shared.rounds, shared.tokens), (1, 0))
            result = await AgentRun(Agent(model), shared=shared).run("good")
            self.assertEqual((result.text, shared.rounds, shared.tokens), ("ok", 2, 3))
            Transport.complete.assert_awaited_once()

    async def test_borrowed_endpoint_timeout_preserves_attempts_and_known_usage(self):
        class Stream:
            close = AsyncMock()

            async def __aiter__(self):
                yield SimpleNamespace(choices=[], usage={"total_tokens": 4})
                raise TimeoutError

        for streaming in (False, True):
            with (
                patch(
                    "yawn_inference.transport.request_completion",
                    side_effect=[Stream() if streaming else TimeoutError()],
                ),
                self.assertRaisesRegex(ModelError, "timeout") as failed,
            ):
                model = InferenceModel(Endpoint(None, "m", 1), streaming=streaming)
                await model.complete(ModelRequest(()))
            self.assertEqual(failed.exception.attempts, 1)
            self.assertEqual(failed.exception.tokens, 4 if streaming else None)
        Stream.close.assert_awaited_once()

    async def test_retry_keeps_reported_charge_without_inventing_a_total(self):
        class Transport:
            complete = AsyncMock(
                side_effect=[
                    InferenceError("timeout", usage={"total_tokens": 3}),
                    Completion("ok"),
                    InferenceError("timeout", usage={"total_tokens": 4}),
                    InferenceError("server"),
                ]
            )

        route = Route("m", "https://example.invalid", "k")
        async with Client(
            {"default": route}, transport=Transport(), retries=1
        ) as client:
            session = Agent(InferenceModel(client), budget=Budget(tokens=9)).session()
            with patch("yawn_inference.client.asyncio.sleep", new_callable=AsyncMock):
                partial = await session.run("first")
                self.assertEqual(partial.reason, "usage_missing")
                self.assertEqual(
                    (partial.attempts, partial.tokens, partial.reported_tokens),
                    (2, None, 3),
                )
                run = session.turn()
                with self.assertRaisesRegex(ModelError, "server") as error:
                    await run.run("second")
            self.assertEqual(error.exception.reported_tokens, 4)
            assert run.result is not None
            self.assertEqual(
                (run.result.attempts, run.result.tokens, run.result.reported_tokens),
                (2, None, 4),
            )
            self.assertEqual(client.usage, {"total_tokens": 7})
            self.assertFalse(session.messages)

    async def test_billed_retry_failure_then_inference_only_resume(self):
        writes = []
        calls: list[Request] = []

        def save():
            writes.append("saved")
            return "ok"

        class Offline:
            async def complete(self, route, request, timeout) -> Completion:
                calls.append(request)
                if len(calls) == 1:
                    return Completion(
                        calls=(Invocation("a", "save", "{}"),),
                        usage={"prompt_tokens": 2, "completion_tokens": 1},
                    )
                if len(calls) in (2, 3):
                    raise InferenceError(
                        "server",
                        usage={
                            "prompt_tokens": 2,
                            "completion_tokens": 0,
                            "total_tokens": 2,
                        },
                    )
                return Completion(
                    "done", usage={"prompt_tokens": 1, "completion_tokens": 1}
                )

        async with Client(
            {"default": Route("m", "https://example.invalid", "k")},
            transport=Offline(),
            retries=1,
        ) as client:
            session = Agent(
                InferenceModel(client), [tool(save, writes=True)], Budget(tokens=10)
            ).session()
            with (
                patch("yawn_inference.client.asyncio.sleep", new_callable=AsyncMock),
                self.assertRaisesRegex(ModelError, "server") as failure,
            ):
                await session.run("save once")
            error = failure.exception
            self.assertEqual(
                (error.tokens, error.input_tokens, error.output_tokens), (4, 4, 0)
            )
            self.assertFalse(session.messages)
            state = session.checkpoint
            assert state is not None
            self.assertEqual((state.rounds, state.calls, state.tokens), (2, 1, 7))
            self.assertEqual([w.status for w in state.writes], ["success"])
            result = await session.resume(inference_only=True)
            self.assertEqual(
                (result.text, result.rounds, result.tokens), ("done", 3, 9)
            )
            self.assertEqual(
                (result.attempts, result.proposals, result.dispatched), (4, 1, 1)
            )
            self.assertEqual(client.usage["total_tokens"], 9)
            self.assertEqual([c.max_tokens for c in calls], [10, 7, 5, 3])
            self.assertFalse(calls[-1].tools)
            self.assertEqual(writes, ["saved"])

    async def test_invalid_stream_exposes_only_known_usage(self):
        class Stream:
            close = AsyncMock()

            async def __aiter__(self):
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(), finish_reason="tool_calls"
                        )
                    ]
                )
                yield SimpleNamespace(choices=[], usage={"prompt_tokens": 2})

        model = InferenceModel(Endpoint(None, "m", 1), streaming=True)
        with (
            patch("yawn_inference.transport.request_completion", return_value=Stream()),
            self.assertRaisesRegex(ModelError, "invalid_tool_calls") as failure,
        ):
            await model.complete(ModelRequest(()))
        error = failure.exception
        self.assertEqual(
            (error.tokens, error.input_tokens, error.output_tokens), (None, 2, None)
        )
        self.assertEqual(error.attempts, 1)
        Stream.close.assert_awaited_once()

    async def test_retry_never_starts_on_unknown_or_exhausted_usage(self):
        for charge, reason in [(None, "usage_missing"), (5, "budget"), (7, "budget")]:
            counts = {} if charge is None else {"total_tokens": charge}

            class Transport:
                complete = AsyncMock(side_effect=InferenceError("server", usage=counts))

            async with Client(
                {"default": Route("m", "https://example.invalid", "k")},
                transport=Transport(),
                retries=2,
            ) as client:
                result = (
                    await Agent(InferenceModel(client), budget=Budget(tokens=5))
                    .session()
                    .run("test")
                )
                self.assertEqual(
                    (result.attempts, result.rounds, result.tokens, result.reason),
                    (1, 1, charge, reason),
                )
                Transport.complete.assert_awaited_once()

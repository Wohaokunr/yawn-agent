from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from test_typed import Evidence, Report

from yawn_agent import Agent, Budget, Reply, Structured, ToolCall, tool


class TypedDelivery(IsolatedAsyncioTestCase):
    async def test_repair_reuses_evidence_and_never_reopens_tools(self):
        encounters = []

        @tool
        def inspect():
            encounters.append(9)
            return "line 9"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("a", "inspect", "{}"),)),
            Reply('{"evidence":[{"line":999}]}'),
            Reply('{"evidence":[{"line":9}]}'),
        ]
        output = Structured(
            Report, validate=lambda r: [e.line for e in r.evidence] == encounters
        )
        result = await Agent(model, [inspect], output=output).session().run("review")
        self.assertEqual(
            (result.reason, result.value, encounters),
            ("stop", Report([Evidence(9)]), [9]),
        )
        request = model.complete.await_args.args[0]
        self.assertFalse(request.tools)
        self.assertIn("validation", request.messages[-1].text)
        self.assertIn("One-based source line", request.messages[0].text)

    async def test_invalid_truncated_and_exhausted_results_stay_uncommitted(self):
        for finish, rounds, expected in (
            ("length", 1, "length"),
            ("stop", 2, "invalid_output"),
            ("stop", 1, "invalid_output"),
        ):
            model = AsyncMock()
            model.complete.return_value = Reply('{"evidence":false}', finish=finish)
            session = Agent(
                model, budget=Budget(rounds=rounds), output=Structured(Report)
            ).session()
            answer = await session.run("review")
            self.assertEqual(
                (answer.reason, answer.value, answer.text), (expected, None, "")
            )
            self.assertEqual(model.complete.await_count, rounds)
            self.assertFalse(session.messages)

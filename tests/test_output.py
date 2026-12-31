from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from test_typed import Evidence, Report

from yawn_agent import (
    Agent,
    ArgumentError,
    Budget,
    Message,
    ModelError,
    Reply,
    Structured,
    ToolCall,
    Wait,
    tool,
)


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
            self.assertEqual(answer.repairs, rounds - 1)
            self.assertEqual(
                answer.issue,
                ("$.evidence", "type") if expected == "invalid_output" else None,
            )
            self.assertFalse(answer.completed)
            self.assertFalse(session.messages)

    async def test_private_context_and_registered_feedback_last_one_turn(self):
        model, events = AsyncMock(), []
        model.complete.side_effect = [
            Reply('{"line":99}', continuation="invalid-private"),
            Reply('{"line":8}'),
            Reply("normal"),
        ]
        session = Agent(model).session(on_event=events.append)
        rules = {"source": ("$.line", "Use the verified line.")}
        spec = Structured(
            Evidence, validate=lambda e: e.line == 8 or "source", rules=rules
        )
        rules["source"] = ("$.line", "SECRET")
        turn = session.turn(output=spec, context=[Message("user", "private-view")])
        async with turn.stream("read") as stream:
            observed = [e async for e in stream]
        assert turn.result is not None
        self.assertEqual(turn.result.require().line, 8)
        self.assertFalse(any(e.text for e in observed + events))
        requests = [c.args[0] for c in model.complete.await_args_list]
        self.assertTrue(all(r.on_text is None for r in requests))
        self.assertEqual(
            requests[1].messages[-1].text,
            "Invalid argument $.line (source) Use the verified line.",
        )
        self.assertNotIn("99", "".join(m.text for m in requests[1].messages))
        self.assertEqual([m.text for m in session.messages], ["read", '{"line":8}'])
        plain = await session.run("next")
        self.assertEqual(plain.text, "normal")
        self.assertEqual(len(model.complete.await_args.args[0].messages), 3)
        with self.assertRaises(ModelError):
            plain.require()
        for check in (lambda _: "SECRET", lambda _: int("SECRET")):
            with self.assertRaisesRegex(
                ArgumentError, r"^Invalid argument \$ \(validation\)$"
            ):
                Structured(Evidence, validate=check).parse('{"line":1}')

    async def test_budget_and_tool_ceiling_rechecked_on_resume(self):
        def read():
            return "ok"

        def private():
            raise AssertionError

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("a", "read", "{}"),)),
            Reply('{"line":9}'),
            Reply("done"),
        ]
        session = Agent(
            model, [tool(read), tool(private)], Budget(rounds=3, max_output_tokens=20)
        ).session(
            allowed_tools=frozenset({"read"}),
            review=lambda _: Wait("confirm", "read?", "v1"),
        )
        output = Structured(Evidence)
        options = {
            "output": output,
            "allowed_tools": frozenset({"private", "read"}),
            "budget": Budget(rounds=2, max_output_tokens=100),
        }
        result = await session.run("read", **options)
        req = model.complete.await_args.args[0]
        self.assertEqual(
            ([t.name for t in req.tools], req.max_output_tokens), (["read"], 20)
        )
        with self.assertRaises(ValueError):
            await session.turn(budget=options["budget"]).resume()
        self.assertEqual(
            (await session.turn(**options).resume({result.waiting[0].id: True}))
            .require()
            .line,
            9,
        )
        self.assertEqual(
            (await session.run("normal", allowed_tools=frozenset({"private"}))).text,
            "done",
        )
        self.assertFalse(model.complete.await_args.args[0].tools)

    async def test_dataclass_shorthand_uses_the_same_contract_and_repairs(self):
        from yawn_agent import SessionGroup

        model = AsyncMock()
        model.complete.side_effect = [
            Reply("{}"),
            Reply('{"line":3}'),
            Reply('{"evidence":[]}'),
            Reply('{"line":5}'),
        ]
        s = Agent(model, output=Evidence).session()
        self.assertEqual((await s.run("line")).require(), Evidence(3))
        self.assertEqual((await s.run("next", output=Report)).require(), Report([]))
        self.assertEqual(
            (await SessionGroup({"a": s}).collect({"a": "vote"}, output=Evidence))[
                "a"
            ].require(),
            Evidence(5),
        )

import json
import unittest
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    ArgumentError,
    Reply,
    ToolCall,
    Wait,
    tool,
)
from yawn_agent.tools import Structured


class Level(Enum):
    WARN = "warning"
    ERROR = "error"


@dataclass
class Evidence:
    line: Annotated[int, "One-based source line"]
    level: Level = Level.WARN
    detail: str | None = "withheld"


@dataclass
class Report:
    evidence: list[Evidence]
    conclusion: str | None = None
    tags: list[str] = field(default_factory=list)


@dataclass
class Recursive:
    item: "Recursive"


def save(value: Report, level: Level | None = Level.ERROR):
    return value


class TypedTools(unittest.IsolatedAsyncioTestCase):
    def test_nullable_and_recursive_definitions(self):
        def ambiguous(value: int | str):
            return value

        def recursive(value: Recursive):
            return value

        for function in (ambiguous, recursive):
            with self.assertRaises(TypeError):
                tool(function)
        spec = tool(save)
        schema = spec.spec.parameters["properties"]
        assert isinstance(schema, dict)
        self.assertEqual(schema["level"]["enum"], ["warning", "error", None])
        self.assertEqual(schema["level"]["default"], "error")
        prop = schema["value"]["properties"]["evidence"]["items"]["properties"]["line"]
        self.assertEqual(prop["description"], "One-based source line")
        self.assertFalse(spec.accepts({"value": {"evidence": [{"line": None}]}}))
        self.assertFalse(spec.accepts({"value": {"evidence": [{"line": True}]}}))
        self.assertFalse(spec.accepts({"value": {"evidence": [], "extra": 0}}))

    async def test_nested_preview_review_dispatch_and_output(self):
        received = []
        inspected = []

        def persist(value: Report, level: Level | None = Level.ERROR):
            received.append((value, level))
            return value

        raw = {"value": {"evidence": [{"line": 1}, {"line": 3, "detail": None}]}}
        call = ToolCall("a", "persist", json.dumps(raw))
        model = AsyncMock()
        proposed = Reply(tool_calls=(call,))
        model.complete.side_effect = [proposed, proposed, Reply("ok")]

        def review(item):
            inspected.append((item.raw_arguments, item.arguments))
            return Wait("confirm", "persist?", "v1")

        agent = Agent(model, [tool(persist, writes=True)])
        preview = await AgentRun(agent, review=review, dry_run=True).run()
        self.assertFalse(received or inspected)
        expected = Report([Evidence(1), Evidence(3, detail=None)])
        normalized = {
            "value": {
                "evidence": [
                    {"line": 1, "level": "warning", "detail": "withheld"},
                    {"line": 3, "level": "warning", "detail": None},
                ],
                "conclusion": None,
                "tags": [],
            },
            "level": "error",
        }
        self.assertEqual(preview.checks[0].arguments, normalized)
        session = agent.session(review=review)
        waiting = await session.run()
        self.assertEqual(inspected[0], (raw, normalized))
        self.assertFalse(received)
        answer = await session.resume({waiting.waiting[0].id: True})
        self.assertEqual((answer.reason, received), ("stop", [(expected, Level.ERROR)]))
        self.assertEqual(json.loads(session.messages[1].text), normalized["value"])

    async def test_user_factory_is_never_run_by_validation(self):
        calls = []

        @dataclass
        class Payload:
            secret: str = field(default_factory=lambda: calls.append(1) or "private")

            def __post_init__(self):
                calls.append(2)

        def handle(data: Payload):
            return data

        model = AsyncMock()
        definition = tool(handle)
        self.assertFalse(definition.accepts({"data": {}}))
        model.complete.return_value = Reply(
            tool_calls=(ToolCall("a", "handle", '{"data":{"secret":"public"}}'),)
        )
        preview = await AgentRun(Agent(model, [definition]), dry_run=True).run()
        self.assertEqual((preview.reason, calls), ("planned", []))

    def test_result_validation_does_not_echo_values(self):
        contract = Structured(Report)
        for text, issue in (
            ('{"evidence":[{"line":"SECRET"}]}', "$.evidence[0].line"),
            ('{"evidence":[{"line":1,"level":"SECRET"}]}', "enum"),
            ('{"evidence":[{}]}', "$.evidence[0].line"),
            ('{"evidence":[],"SECRET":1}', "additionalProperties"),
            ('{"evidence":[],"evidence":[]}', "json_object"),
            ('{"evidence":[{"line":NaN}]}', "json_object"),
            ('{"evidence":[{"line":1e999}]}', "json_object"),
        ):
            with self.assertRaises(ArgumentError) as error:
                contract.parse(text)
            self.assertIn(issue, str(error.exception))
            self.assertNotIn("SECRET", str(error.exception))
            self.assertIsNone(error.exception.expected)

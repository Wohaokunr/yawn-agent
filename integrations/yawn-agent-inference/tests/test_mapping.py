import unittest

from yawn_agent import (
    Media,
    Message,
    ModelError,
    ModelRequest,
    Reply,
    ToolCall,
    ToolSpec,
)
from yawn_inference import Completion, Delta, StreamCollector

from yawn_agent_inference import assistant_message, replay_batch, reply, translate


class MappingTests(unittest.TestCase):
    def test_assistant_replay_protects_reasoning_and_preserves_ids(self):
        from types import SimpleNamespace

        turn = Reply(
            tool_calls=(ToolCall("b", "read", "{}"), ToolCall("a", "list", "{}")),
            continuation=SimpleNamespace(reasoning_content="private"),
        )
        self.assertNotIn("reasoning_content", assistant_message(turn))
        data = assistant_message(turn, include_reasoning=True)
        self.assertEqual([item["id"] for item in data["tool_calls"]], ["b", "a"])
        self.assertEqual(data["reasoning_content"], "private")

    def test_roles_media_and_tool_declarations(self):
        request = ModelRequest(
            (
                Message("developer", "constraints"),
                Message(
                    "user",
                    "read",
                    (Media("image", "https://example.invalid/x"), Media("file", "id")),
                ),
            ),
            (ToolSpec("read", "read", {"type": "object"}),),
        )
        output = translate(request)
        self.assertEqual(output.messages[0]["role"], "developer")
        self.assertEqual(output.modalities, {"image", "text", "file"})
        self.assertEqual(output.messages[1]["content"][1]["type"], "image_url")
        self.assertEqual(output.tools[0]["function"]["name"], "read")
        with self.assertRaises(ModelError):
            translate(
                ModelRequest(
                    (Message("user", "", (Media("audio", "data", "unsupported"),)),)
                )
            )

    def test_interleaved_calls(self):
        state = StreamCollector()
        for part in [
            Delta(index=1, call_id="b", name="second", arguments="{"),
            Delta(index=0, call_id="a", name="first", arguments="{}"),
            Delta(index=1, arguments="}"),
            Delta(finish="tool_calls"),
            Delta(usage={"total_tokens": 0}),
        ]:
            state.feed(part)
        result = reply(state.result())
        self.assertEqual(
            [(call.id, call.arguments) for call in result.tool_calls],
            [("a", "{}"), ("b", "{}")],
        )
        self.assertEqual(result.tokens, 0)
        self.assertIsNone(reply(Completion()).tokens)

    def test_replay_cannot_leave_an_unpaired_call(self):
        messages = []
        turn = Reply(tool_calls=(ToolCall("a", "read", "{}"),))
        with self.assertRaises(ModelError):
            replay_batch(messages, turn, ())
        self.assertFalse(messages)
        replay_batch(messages, turn, ("answer",))
        self.assertEqual(
            messages[-1], {"role": "tool", "tool_call_id": "a", "content": "answer"}
        )

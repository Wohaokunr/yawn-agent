import json
import unittest
from types import SimpleNamespace

from yawn_inference import (
    Completion,
    Delta,
    Invocation,
    StreamCollector,
    request_params,
)

from yawn_agent import (
    Media,
    Message,
    ModelError,
    ModelRequest,
    Reply,
    ToolCall,
    ToolSpec,
)
from yawn_agent.integrations.inference import (
    assistant_message,
    provider_reply,
    replay_batch,
    reply,
    translate,
    usage_fields,
)


class MappingTests(unittest.TestCase):
    def test_attempts_distinguish_not_sent_from_missing_usage(self):
        self.assertEqual(usage_fields({}, attempts=0)["tokens"], 0)
        self.assertIsNone(usage_fields({})["tokens"])
        partial = usage_fields({"reported_tokens": 3, "prompt_tokens": 2}, attempts=2)
        self.assertEqual(
            partial,
            {
                "attempts": 2,
                "tokens": None,
                "reported_tokens": 3,
                "input_tokens": 2,
                "output_tokens": None,
            },
        )

    def test_output_limit_and_reported_token_categories_are_independent(self):
        messages = (Message("user", "question"),)
        for remaining, limit, expected in (
            (40, 12, 12),
            (8, 12, 8),
            (None, 8, 8),
            (9, None, 9),
            (None, None, None),
        ):
            request = ModelRequest(
                messages, remaining_tokens=remaining, max_output_tokens=limit
            )
            self.assertEqual(translate(request).max_tokens, expected)

        capped = translate(ModelRequest(messages, remaining_tokens=10, input_reserve=7))
        self.assertEqual((capped.max_tokens, capped.input_reserve), (3, 7))

        usage = {"input_tokens": 4, "output_tokens": 0}
        for result in (
            provider_reply(SimpleNamespace(tool_calls=[None]), usage=usage),
            provider_reply(SimpleNamespace(content="done"), usage=usage),
            reply(Completion("ok", usage=usage)),
        ):
            self.assertEqual(
                (result.tokens, result.input_tokens, result.output_tokens), (4, 4, 0)
            )
        self.assertIsNone(reply(Completion("missing")).input_tokens)

    def test_assistant_replay_protects_reasoning_and_preserves_ids(self):
        turn = Reply(
            tool_calls=(ToolCall("b", "read", "{}"), ToolCall("a", "list", "{}")),
            continuation=SimpleNamespace(reasoning_content="private"),
        )
        self.assertNotIn("reasoning_content", assistant_message(turn))
        data = assistant_message(turn, include_reasoning=True)
        self.assertEqual([item["id"] for item in data["tool_calls"]], ["b", "a"])
        self.assertEqual(data["reasoning_content"], "private")

    def test_provider_mutations_do_not_change_future_schemas_or_other_tools(self):
        schema = {"type": "object", "properties": {"value": {"type": "integer"}}}
        tools = tuple(ToolSpec(name, name, schema) for name in ("read", "add"))
        req = ModelRequest((Message("user", "hello"),), tools)
        wire = request_params("m", translate(req), responses=True, stream=False)
        wire["tools"][0]["parameters"]["properties"].clear()
        self.assertEqual(wire["tools"][1]["parameters"], schema)
        self.assertEqual(tools[0].parameters, schema)
        again = translate(req)
        self.assertEqual(again.tools[0]["function"]["parameters"], schema)
        self.assertEqual([t["function"]["name"] for t in again.tools], ["read", "add"])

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

    def test_replay_rejects_ambiguous_or_incomplete_batches_atomically(self):
        call = ToolCall("id", "read", "{}")
        for turn, outputs in (
            (Reply(tool_calls=(call, call)), ("one", "two")),
            (Reply(tool_calls=(ToolCall("", "read", "{}"),)), ("one",)),
            (Reply(tool_calls=(call,), finish="length"), ("one",)),
            (Reply(tool_calls=(call,)), tuple(json.loads("[null]"))),
        ):
            transcript = [{"role": "user", "content": "read"}]
            with self.assertRaises(ModelError):
                replay_batch(transcript, turn, outputs)
            self.assertEqual(len(transcript), 1)

    def test_normalized_completions_are_never_decoded_as_sdk_messages(self):
        value = Completion(
            "reading",
            (Invocation("a", "read", "{}"),),
            "tool_calls",
            {"total_tokens": 7},
            continuation=object(),
        )
        result = provider_reply(value)
        self.assertEqual(result, reply(value))
        self.assertIs(result.continuation, value.continuation)
        rejected = provider_reply(
            SimpleNamespace(tool_calls=[None]),
            usage={"input_tokens": 4, "output_tokens": 0},
        )
        self.assertEqual((rejected.finish, rejected.tokens), ("invalid_tool_calls", 4))
        partial = Completion("partial", value.calls, "length", value.usage, object())
        self.assertEqual(reply(partial).tool_calls, ())
        self.assertIsNone(reply(partial).continuation)

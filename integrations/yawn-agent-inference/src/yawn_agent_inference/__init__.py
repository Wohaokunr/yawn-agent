"""The only package that imports both APIs."""

from __future__ import annotations

from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from yawn_agent import ModelError, Reply, ToolCall
from yawn_inference import (
    Completion,
    InferenceError,
    Request,
    StreamCollector,
    message_result,
)

if TYPE_CHECKING:
    from yawn_agent import Media, Message, ModelRequest
    from yawn_inference import Client, Endpoint


def _media(part: Media) -> dict[str, Any]:
    if not part.source:
        raise ModelError("empty_media")
    if part.kind == "image":
        return {"type": "image_url", "image_url": {"url": part.source}}
    if part.kind == "file":
        return {"type": "file", "file": {"file_id": part.source}}
    if part.kind == "audio" and part.format in {"wav", "mp3"}:
        return {
            "type": "input_audio",
            "input_audio": {"data": part.source, "format": part.format},
        }
    raise ModelError("unsupported_media")


def _message(item: Message, include_reasoning: bool) -> dict[str, Any]:
    if item.role not in {"system", "developer", "user", "assistant", "tool"}:
        raise ModelError("unsupported_role")
    data: dict[str, Any] = {"role": item.role, "content": item.text}
    if item.role == "tool":
        if not item.call_id:
            raise ModelError("missing_call_id")
        data["tool_call_id"] = item.call_id
    elif item.call_id:
        raise ModelError("unexpected_call_id")
    if item.media:
        if item.role != "user":
            raise ModelError("unsupported_media_role")
        data["content"] = [
            *([{"type": "text", "text": item.text}] if item.text else []),
            *(_media(part) for part in item.media),
        ]
    if item.calls:
        if item.role != "assistant":
            raise ModelError("unsupported_calls")
        return assistant_message(
            Reply(item.text, item.calls, continuation=item.continuation),
            include_reasoning=include_reasoning,
        )
    return data


def assistant_message(
    reply: Reply, *, include_reasoning: bool = False
) -> dict[str, Any]:
    """Replay one model tool turn. Reasoning stays private unless the route requires it."""
    if not reply.tool_calls:
        raise ModelError("missing_tool_calls")
    data: dict[str, Any] = {
        "role": "assistant",
        "content": reply.content or None,
        "tool_calls": [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in reply.tool_calls
        ],
    }
    if reply.continuation is None:
        return data
    from yawn_inference.openai import assistant_turn

    if include_reasoning:
        reasoning = getattr(reply.continuation, "reasoning_content", None)
        if reasoning is not None:
            data["reasoning_content"] = reasoning
    return assistant_turn(reply.continuation, data)


def replay_batch(
    messages: list[dict[str, Any]],
    reply: Reply,
    outputs: tuple[str, ...],
    *,
    include_reasoning: bool = False,
) -> None:
    """Append one complete, correlated tool exchange to a native chat transcript."""
    if len(outputs) != len(reply.tool_calls):
        raise ModelError("unpaired_tool_output")
    assistant = assistant_message(reply, include_reasoning=include_reasoning)
    messages.append(assistant)
    messages.extend(
        {"role": "tool", "tool_call_id": call.id, "content": content}
        for call, content in zip(reply.tool_calls, outputs, strict=True)
    )


def translate(request: ModelRequest, *, include_reasoning: bool = False) -> Request:
    return Request(
        tuple(_message(item, include_reasoning) for item in request.messages),
        tuple(
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in request.tools
        ),
        request.remaining_tokens,
        frozenset(
            {"text", *(part.kind for msg in request.messages for part in msg.media)}
        ),
    )


def reply(value: Completion) -> Reply:
    calls = tuple(ToolCall(item.id, item.name, item.arguments) for item in value.calls)
    if value.finish not in {"stop", "tool_calls"}:
        calls = ()
    return Reply(
        value.text,
        calls,
        value.finish,
        value.usage.get("total_tokens"),
        value.continuation,
    )


def provider_reply(
    message: object, finish: str | None = None, *, usage: dict[str, int] | None = None
) -> Reply:
    """Accept a native Reply or decode an external provider's message once."""
    if isinstance(message, Reply):
        return message
    try:
        return reply(message_result(message, finish, usage))
    except InferenceError as error:
        return Reply(finish=error.kind)


@dataclass(frozen=True, slots=True)
class InferenceModel:
    client: Client | Endpoint
    route: str = "default"
    streaming: bool = False
    include_reasoning: bool = False

    async def complete(self, request: ModelRequest | Request) -> Reply:
        """Use native prompts directly, including private continuation objects."""
        if isinstance(request, Request):
            data, on_text = request, None
        else:
            data = translate(request, include_reasoning=self.include_reasoning)
            on_text = request.on_text
        try:
            if not self.streaming and on_text is None:
                return reply(await self.client.complete(data, route=self.route))
            collector = StreamCollector()
            async with aclosing(self.client.stream(data, route=self.route)) as stream:
                async for delta in stream:
                    collector.feed(delta)
                    if delta.text and on_text is not None:
                        await on_text(delta.text)
            return reply(collector.result())
        except InferenceError as exc:
            raise ModelError(exc.kind) from exc


__all__ = [
    "InferenceModel",
    "assistant_message",
    "provider_reply",
    "replay_batch",
    "reply",
    "translate",
]

"""The only package that imports both APIs."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from yawn_agent import ModelError, Reply, ToolCall
from yawn_inference import (
    Client,
    Completion,
    Endpoint,
    InferenceError,
    Request,
    Route,
    assistant_payload,
    classify_llm_error,
    collect_stream,
    message_result,
    usage_tokens,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from yawn_agent import Media, Message, ModelRequest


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
    if item.calls or (item.role == "assistant" and item.continuation is not None):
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
    """Carry opaque state even when a tool-enabled turn ended with text."""
    if reply.tool_calls:
        ids = {c.id for c in reply.tool_calls if isinstance(c.id, str) and c.id.strip()}
        if len(ids) != len(reply.tool_calls) or reply.finish not in {
            "stop",
            "tool_calls",
            "function_call",
        }:
            raise ModelError("invalid_tool_calls")
    return assistant_payload(
        reply.content or "",
        ((c.id, c.name, c.arguments) for c in reply.tool_calls),
        continuation=reply.continuation,
        include_reasoning=include_reasoning,
    )


def replay_batch(
    messages: list[dict[str, Any]],
    reply: Reply,
    outputs: tuple[str, ...],
    *,
    include_reasoning: bool = False,
) -> None:
    """Append one complete, correlated tool exchange to a native chat transcript."""
    if not reply.tool_calls:
        raise ModelError("missing_tool_calls")
    if (
        isinstance(outputs, str)
        or len(outputs) != len(reply.tool_calls)
        or any(not isinstance(output, str) for output in outputs)
    ):
        raise ModelError("unpaired_tool_output")
    assistant = assistant_message(reply, include_reasoning=include_reasoning)
    messages.append(assistant)
    messages.extend(
        {"role": "tool", "tool_call_id": call.id, "content": content}
        for call, content in zip(reply.tool_calls, outputs, strict=True)
    )


def translate(request: ModelRequest, *, include_reasoning: bool = False) -> Request:
    limits = (request.max_output_tokens, request.remaining_tokens)
    limit = min((n for n in limits if n is not None), default=None)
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
        limit,
        frozenset(
            {"text", *(part.kind for msg in request.messages for part in msg.media)}
        ),
        current=request.current,
        token_budget=request.remaining_tokens,
        input_reserve=request.input_reserve,
    )


class UsageFields(TypedDict):
    attempts: int | None
    tokens: int | None
    reported_tokens: int
    input_tokens: int | None
    output_tokens: int | None


def usage_fields(usage: dict[str, int], *, attempts: int | None = None) -> UsageFields:
    """Map a transport report without treating missing measurements as zero."""
    missing = 0 if attempts == 0 and not usage else None
    return {
        "attempts": attempts,
        "tokens": usage.get("total_tokens", missing),
        "reported_tokens": usage.get("reported_tokens", 0),
        "input_tokens": usage.get("prompt_tokens", missing),
        "output_tokens": usage.get("completion_tokens", missing),
    }


def reply(value: Completion) -> Reply:
    return Reply(
        value.text,
        tuple(ToolCall(item.id, item.name, item.arguments) for item in value.calls),
        value.finish,
        continuation=value.continuation,
        **usage_fields(value.usage),
    )


def provider_reply(
    message: object, finish: str | None = None, *, usage: dict[str, int] | None = None
) -> Reply:
    """Use native replies and completions directly. Decode only external messages."""
    if isinstance(message, Reply):
        return message
    if isinstance(message, Completion):
        return reply(message)
    counts = usage_tokens({"usage": usage}) if usage else {}
    try:
        return reply(message_result(message, finish, counts))
    except InferenceError as error:
        return reply(Completion(finish=error.kind, usage=counts))


@dataclass(frozen=True, slots=True)
class InferenceModel:
    client: Client | Endpoint
    route: str = "default"
    streaming: bool = False
    include_reasoning: bool = False

    async def complete(self, request: ModelRequest | Request) -> Reply:
        """Use native prompts directly, including private continuation objects."""
        attempts = 0

        def record() -> None:
            nonlocal attempts
            if observer:
                observer()
            attempts += 1

        try:
            if isinstance(request, Request):
                data, on_text = request, None
            else:
                data = translate(request, include_reasoning=self.include_reasoning)
                on_text = request.on_text
            observer = data.on_attempt
            data = replace(data, on_attempt=record)
            if not self.streaming and on_text is None:
                result = await self.client.complete(data, route=self.route)
            else:
                stream = self.client.stream(data, route=self.route)
                result = await collect_stream(stream, on_text=on_text)
            return replace(reply(result), attempts=attempts)
        except InferenceError as exc:
            counts = usage_fields(exc.usage, attempts=attempts)
            if exc.kind in {"budget", "usage_missing"}:
                return Reply("", (), finish=exc.kind, **counts)
            raise ModelError(exc.kind, **counts) from exc
        except ModelError as exc:
            exc.attempts = attempts
            if not attempts and all(
                n is None for n in (exc.tokens, exc.input_tokens, exc.output_tokens)
            ):
                exc.tokens = exc.input_tokens = exc.output_tokens = 0
            raise
        except Exception as exc:
            # Borrowed endpoints leave SDK errors intact for host retry policy.
            if (
                not isinstance(self.client, Endpoint)
                or classify_llm_error(exc) != "timeout"
            ):
                raise
            raise ModelError(
                "timeout",
                **usage_fields(self.client.usage, attempts=attempts),
            ) from None


@asynccontextmanager
async def openai_model(
    model: str,
    *,
    api_key: str,
    base_url: str = "https://api.openai.com/v1",
    api: Literal["chat", "responses"] = "chat",
) -> AsyncIterator[InferenceModel]:
    """Own one OpenAI-compatible connection for the enclosing block."""
    route = Route(model, base_url, api_key, api=api)
    async with Client({"default": route}) as client:
        yield InferenceModel(client)


__all__ = [
    "InferenceModel",
    "UsageFields",
    "assistant_message",
    "openai_model",
    "provider_reply",
    "replay_batch",
    "reply",
    "translate",
    "usage_fields",
]

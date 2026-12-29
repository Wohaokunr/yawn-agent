"""Provider-neutral model port. No host state is stored on definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping, Protocol


@dataclass(frozen=True, slots=True)
class Media:
    kind: Literal["image", "audio", "file"]
    source: str
    format: str = ""


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class Message:
    role: Literal["system", "developer", "user", "assistant", "tool"]
    text: str
    media: tuple[Media, ...] = ()
    calls: tuple[ToolCall, ...] = ()
    call_id: str = ""
    continuation: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ModelRequest:
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    remaining_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class Reply:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish: str = "stop"
    tokens: int | None = None
    continuation: object = field(default=None, repr=False, compare=False)


class Model(Protocol):
    async def complete(self, request: ModelRequest) -> Reply: ...


class ModelError(Exception):
    """Classified failure without upstream payloads or secrets."""

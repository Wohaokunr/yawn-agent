"""Provider-neutral model port. No host state is stored on definitions."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol


@dataclass(frozen=True, slots=True)
class Media:
    kind: Literal["image", "audio", "file"]
    source: str = field(repr=False)
    format: str = ""


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Message:
    role: Literal["system", "developer", "user", "assistant", "tool"]
    text: str = field(repr=False)
    media: tuple[Media, ...] = ()
    calls: tuple[ToolCall, ...] = ()
    call_id: str = ""
    continuation: object = field(default=None, repr=False, compare=False)


def committed_rows(messages: Iterable[Message]) -> list[Message]:
    """Remove private provider state without cloning ordinary messages."""
    return [
        replace(m, continuation=None) if m.continuation is not None else m
        for m in messages
    ]


@dataclass(frozen=True, slots=True, init=False)
class ToolSpec:
    """Capture once. Mutating a provider's schema cannot change a later request."""

    name: str
    description: str
    _schema: str = field(repr=False)

    def __init__(self, name: str, description: str, parameters: Mapping[str, object]):
        if not name.strip() or name != name.strip():
            raise ValueError("Invalid tool name")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(
            self, "_schema", json.dumps(dict(parameters), allow_nan=False)
        )

    @property
    def parameters(self) -> dict[str, object]:
        return json.loads(self._schema)


@dataclass(frozen=True, slots=True)
class ModelRequest:
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...] = ()
    remaining_tokens: int | None = None
    on_text: Callable[[str], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )
    current: Callable[[], Awaitable[bool]] | None = field(
        default=None, repr=False, compare=False
    )
    max_output_tokens: int | None = None
    input_reserve: int = 0


@dataclass(frozen=True, slots=True)
class Reply:
    content: str = field(default="", repr=False)
    tool_calls: tuple[ToolCall, ...] = ()
    finish: str = "stop"
    tokens: int | None = None
    continuation: object = field(default=None, repr=False, compare=False)
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int | None = None
    reported_tokens: int = field(default=0, kw_only=True)


class Model(Protocol):
    async def complete(self, request: ModelRequest) -> Reply: ...


class ModelError(Exception):
    """Classified failure without upstream payloads or secrets."""

    def __init__(
        self,
        reason: str = "",
        *,
        tokens: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        attempts: int | None = None,
        reported_tokens: int = 0,
    ) -> None:
        super().__init__(reason)
        self.attempts = attempts
        self.reported_tokens = reported_tokens
        self.tokens = tokens
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

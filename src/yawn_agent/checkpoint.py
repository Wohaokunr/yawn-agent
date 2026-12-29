"""Data-only stops. The host owns authentication and durable single-use claims."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from .engine import Budget
from .model import Media, Message, ToolCall
from .tools import ToolLimits

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


@dataclass(frozen=True, slots=True)
class Wait:
    """Reference must identify the concrete authority, target and resource revision."""

    kind: Literal["confirm", "ask", "external"]
    prompt: str = field(repr=False)
    reference: str = field(repr=False)

    def __post_init__(self) -> None:
        if self.kind not in ("confirm", "ask", "external") or not self.reference:
            raise ValueError("Missing operation binding")


@dataclass(frozen=True, slots=True)
class Pending:
    call: ToolCall
    wait: Wait
    id: str = field(default_factory=lambda: uuid4().hex)
    answer: bool | str | None = field(default=None, repr=False)

    def respond(self, value: str | bool) -> Pending:
        if self.answer is not None or not (
            value is False
            or (
                value is True if self.wait.kind == "confirm" else isinstance(value, str)
            )
        ):
            raise ValueError("Invalid or duplicate response")
        return replace(self, answer=value)


@dataclass(frozen=True, slots=True, repr=False)
class Checkpoint:
    """Only the unexecuted suffix can be resumed. No clients, callbacks or provider state."""

    run_id: str
    scope: str
    budget: Budget
    rounds: int
    calls: int
    tokens: int | None
    input_tokens: int | None
    output_tokens: int | None
    elapsed: float
    seen: frozenset[str]
    history: tuple[Message, ...]
    protected_from: int
    operations: tuple[ToolCall, ...]
    waiting: tuple[Pending, ...]
    groups: frozenset[str]
    allowed: frozenset[str] | None
    binding: tuple[str, ...]
    guards: tuple[bool, ...]
    shared_id: str
    parent_id: str
    id: str = field(default_factory=lambda: uuid4().hex)
    writes: tuple[tuple[str, int], ...] = ()

    def respond(self, answers: Mapping[str, bool | str]) -> tuple[Pending, ...]:
        if set(answers) - {p.id for p in self.waiting}:
            raise ValueError("Unknown confirmation request")
        return tuple(
            p.respond(answers[p.id]) if p.id in answers else p for p in self.waiting
        )

    def dumps(self, accept: Callable[[Checkpoint], bool]) -> str:
        """Only store a snapshot if its content is safe for the target store."""
        if accept(self) is not True:
            raise ValueError("Snapshot rejected")
        return json.dumps(asdict(self), default=sorted, allow_nan=False)

    @classmethod
    def load(cls, source: str, claim: Callable[[str, str], bool]) -> Checkpoint:
        """Load trusted host data. Atomically consume id within its original scope."""
        data = json.loads(source)
        opts = data["budget"]
        opts["batch"] = ToolLimits(**opts["batch"])
        data["budget"] = Budget(**opts)
        data["writes"] = tuple((key, step) for key, step in data["writes"])
        for key in ("groups", "allowed", "seen"):
            if data[key] is not None:
                data[key] = frozenset(data[key])
        data["binding"] = tuple(data["binding"])
        data["guards"] = tuple(data["guards"])
        data["operations"] = tuple(ToolCall(**c) for c in data["operations"])
        data["waiting"] = tuple(
            Pending(ToolCall(**p["call"]), Wait(**p["wait"]), p["id"], p["answer"])
            for p in data["waiting"]
        )
        for item in data["history"]:
            item["calls"] = tuple(ToolCall(**c) for c in item["calls"])
            item["media"] = tuple(Media(**m) for m in item["media"])
        data["history"] = tuple(Message(**m) for m in data["history"])
        state = cls(**data)
        if claim(state.scope, state.id) is not True:
            raise ValueError("Stale checkpoint")
        return state

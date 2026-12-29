"""Data-only stops. The host owns authentication and durable single-use claims."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from .engine import Budget
from .model import Media, Message, Reply, ToolCall
from .tools import unique_json_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping


def _encode(value: Any) -> Any:
    if isinstance(value, frozenset):
        return sorted(value)
    return {f.name: getattr(value, f.name) for f in fields(value) if f.init}


def _messages(rows: list[dict[str, Any]]) -> tuple[Message, ...]:
    return tuple(
        Message(
            item["role"],
            item["text"],
            media=tuple(Media(**m) for m in item["media"]),
            calls=tuple(ToolCall(**c) for c in item["calls"]),
            call_id=item["call_id"],
        )
        for item in rows
    )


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


@dataclass(frozen=True, slots=True)
class WriteReceipt:
    """One dispatch within a task. Never stores the unprojected tool result."""

    call: ToolCall = field(repr=False)
    step: int
    key: str = field(repr=False)
    status: Literal["success", "unknown", "not_executed"]
    id: str = field(default_factory=lambda: uuid4().hex)
    reference: str = field(default="", repr=False)
    dispatched: bool = True


def paired_history(
    messages: Iterable[Message],
    protected_from: int,
    writes: list[WriteReceipt],
    prefix: tuple[Reply, list[str]] | None,
) -> tuple[Message, ...]:
    """Drop provider state and pair committed operations even before replay."""
    history = [
        replace(m, continuation=None) if m.continuation is not None else m
        for m in messages
    ]
    if prefix and prefix[1]:
        reply, outputs = prefix
        calls = reply.tool_calls[: len(outputs)]
        history.append(Message("assistant", reply.content, calls=calls))
        history.extend(
            Message("tool", text, call_id=call.id)
            for call, text in zip(calls, outputs, strict=True)
        )
    paired = {m.call_id for m in history[protected_from:] if m.role == "tool"}
    for receipt in writes:
        if receipt.call.id not in paired:
            history.append(Message("assistant", "", calls=(receipt.call,)))
            history.append(
                Message(
                    "tool",
                    "Write completed."
                    if receipt.status == "success"
                    else "Write not executed."
                    if receipt.status == "not_executed"
                    else "Verify before retrying.",
                    call_id=receipt.call.id,
                )
            )
    return tuple(history)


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
    writes: tuple[WriteReceipt, ...] = ()
    task_id: str = field(default_factory=lambda: uuid4().hex)
    attempts: int | None = 0
    proposals: int = 0
    dispatched: int = 0
    reused: int = 0
    repairs: int = 0
    selected: frozenset[str] = frozenset()
    contract: str = ""
    _spent: bool = field(default=False, init=False, compare=False)

    def _consume(self) -> None:
        if self._spent:
            raise ValueError("Stale checkpoint")
        object.__setattr__(self, "_spent", True)

    def resolved(self, outcome: Literal["success", "not_executed"]) -> Checkpoint:
        last = self.writes[-1]
        if last.status != "unknown" or outcome not in ("success", "not_executed"):
            raise ValueError("Expected a verified outcome")
        success = outcome == "success"
        writes = (
            *self.writes[:-1],
            replace(last, status=outcome, dispatched=last.dispatched or success),
        )
        text = "Verified completed." if success else "Verified not executed."
        history = tuple(
            replace(m, text=text)
            if index >= self.protected_from
            and m.role == "tool"
            and m.call_id == last.call.id
            else m
            for index, m in enumerate(self.history)
        )
        self._consume()
        return replace(
            self,
            id=uuid4().hex,
            writes=writes,
            history=history,
            dispatched=self.dispatched + int(success and not last.dispatched),
        )

    def respond(self, answers: Mapping[str, bool | str]) -> tuple[Pending, ...]:
        if set(answers) - {p.id for p in self.waiting}:
            raise ValueError("Unknown confirmation request")
        return tuple(
            p.respond(answers[p.id]) if p.id in answers else p for p in self.waiting
        )

    def dumps(self, accept: Callable[[Checkpoint], bool]) -> str:
        """Only store a snapshot if its content is safe for the target store."""
        if self._spent or accept(self) is not True:
            raise ValueError("Snapshot rejected")
        return json.dumps(
            {"format": 1, **_encode(self)},
            default=_encode,
            allow_nan=False,
            separators=(",", ":"),
        )

    @classmethod
    def load(cls, source: str, claim: Callable[[str, str], bool]) -> Checkpoint:
        """Load trusted host data. Atomically consume id within its original scope."""
        data = json.loads(source, object_pairs_hook=unique_json_fields)
        if (
            not isinstance(data, dict)
            or type(data.get("format")) is not int
            or data.pop("format") != 1
            or "task_id" not in data
        ):
            raise ValueError("Resolve incompatible checkpoints before upgrading")
        data["budget"] = Budget._load(data["budget"])
        data["writes"] = tuple(
            WriteReceipt(**{**item, "call": ToolCall(**item["call"])})
            for item in data["writes"]
        )
        for key in ("groups", "allowed", "seen", "selected"):
            if data[key] is not None:
                data[key] = frozenset(data[key])
        data["binding"] = tuple(data["binding"])
        data["guards"] = tuple(data["guards"])
        data["operations"] = tuple(ToolCall(**c) for c in data["operations"])
        data["waiting"] = tuple(
            Pending(ToolCall(**p["call"]), Wait(**p["wait"]), p["id"], p["answer"])
            for p in data["waiting"]
        )
        data["history"] = _messages(data["history"])
        state = cls(**data)
        if claim(state.scope, state.id) is not True:
            raise ValueError("Stale checkpoint")
        return state

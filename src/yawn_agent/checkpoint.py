"""Data-only stops. The host owns authentication and durable single-use claims."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass, field, fields, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from .budget import Budget
from .model import Media, Message, Reply, ToolCall, committed_rows
from .tools import unique_json_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from .tools import Structured, Tool


def tool_bindings(
    tools: dict[str, Tool],
    catalog: Sequence[Tool],
    allowed: frozenset[str] | None,
    operations: tuple[ToolCall, ...],
    history: tuple[Message, ...],
    boundary: int,
) -> tuple[str, ...]:
    # Pending calls and receipts need the active directory. Completed reads
    # can come from a group no longer offered to the model.
    keys = [t._binding if (t := tools.get(call.name)) else "" for call in operations]
    for row in history[boundary:]:
        for call in row.calls:
            definition = tools.get(call.name)
            if definition is None and catalog:
                definition = next(
                    (
                        t
                        for t in catalog
                        if t.spec.name == call.name
                        and not t.writes
                        and (allowed is None or call.name in allowed)
                    ),
                    None,
                )
            keys.append(definition._binding if definition else "")
    return tuple(keys)


def output_binding(spec: Structured | None, context: bool) -> str:
    # The host rebinds business predicates and ephemeral context on resume.
    # A plain turn must never resume a task that required validation.
    if spec is None and not context:
        return ""
    signature = (
        (
            spec.instructions,
            spec.validate is not None,
            spec.repairs,
            sorted(spec.rules.items()),
        )
        if spec
        else None,
        context,
    )
    return sha256(repr(signature).encode()).hexdigest()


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

    redeliver: bool = field(default=False, kw_only=True)

    def respond(self, value: str | bool) -> Pending:
        if self.redeliver and not isinstance(value, str):
            raise ValueError("Resubmit the result, do not repeat the operation")
        if self.answer is not None or not (
            value is False
            or (
                value is True if self.wait.kind == "confirm" else isinstance(value, str)
            )
        ):
            raise ValueError("Invalid or duplicate response")
        return replace(self, answer=value, redeliver=False)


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
    index: int = field(default=0, kw_only=True)
    number: int = field(default=0, kw_only=True)


def append_exchange(
    history: list[Message],
    reply: Reply,
    outputs: list[str],
    *,
    continuation: object = None,
) -> None:
    """Pair only the completed prefix. Durable history never carries provider state."""
    calls = reply.tool_calls[: len(outputs)]
    history.append(
        Message("assistant", reply.content, calls=calls, continuation=continuation)
    )
    history.extend(
        Message("tool", text, call_id=call.id)
        for call, text in zip(calls, outputs, strict=True)
    )


def paired_history(
    messages: Iterable[Message],
    protected_from: int,
    writes: list[WriteReceipt],
    prefix: tuple[Reply, list[str]] | None,
) -> tuple[Message, ...]:
    """Drop provider state and pair committed operations even before replay."""
    history = committed_rows(messages)
    if prefix and prefix[1]:
        append_exchange(history, *prefix)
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
    reported_tokens: int = 0
    selected: frozenset[str] = frozenset()
    contract: str = ""
    indices: tuple[int, ...] = ()
    reconciliation_only: bool = False
    _spent: bool = field(default=False, init=False, compare=False)

    def _detach(self, external_writes: frozenset[str] = frozenset()) -> Checkpoint:
        """Withdraw the transcript and grant, retaining only host operation IDs and costs."""
        self._consume()
        writes = tuple(
            replace(w, call=ToolCall(w.id, "", "{}"), key="", reference="")
            for w in self.writes
        )
        received = tuple(
            WriteReceipt(
                ToolCall(p.id, "", "{}"), self.rounds - 1, "", "success", id=p.id
            )
            for p in self.waiting
            if p.call.name in external_writes
            and p.wait.kind == "external"
            and (p.redeliver or isinstance(p.answer, str))
        )
        # Reconciliation always addresses the single trailing unknown.
        if received:
            at = len(writes) - int(bool(writes) and writes[-1].status == "unknown")
            writes = (*writes[:at], *received, *writes[at:])
        return replace(
            self,
            id=uuid4().hex,
            scope="",
            history=(),
            protected_from=0,
            seen=frozenset(w.id for w in writes),
            writes=writes,
            operations=(),
            indices=(),
            waiting=(),
            binding=(),
            guards=(),
            groups=frozenset(),
            selected=frozenset(),
            allowed=frozenset(),
            contract="",
            reconciliation_only=True,
        )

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

    def _answers(
        self, answers: Mapping[str, bool | str], cap: Budget, inference_only: bool
    ) -> tuple[Pending, ...]:
        """Check outstanding obligations before changing ownership."""
        if self._spent or self.reconciliation_only:
            raise ValueError("Missing or mismatched checkpoint")
        if cap.seconds is not None and self.elapsed >= cap.seconds:
            raise asyncio.TimeoutError
        external = any(p.wait.kind == "external" for p in self.waiting)
        if inference_only:
            if answers or (self.operations and (not self.writes or external)):
                raise ValueError("Cannot skip outstanding operations")
            return ()
        if external:
            _, left = cap.remaining(
                rounds=self.rounds,
                tool_calls=self.calls,
                tokens=self.tokens,
                seconds=self.elapsed,
            )
            if (
                not left
                or (
                    left.tool_calls is not None
                    and len(self.operations) > left.tool_calls
                )
                or len(self.operations) > cap.batch.calls
                or any(len(c.arguments) > cap.batch.arguments for c in self.operations)
            ):
                raise ValueError(
                    "Verify outstanding external operations before tightening limits"
                )
        return self.respond(answers)

    def respond(self, answers: Mapping[str, bool | str]) -> tuple[Pending, ...]:
        if self._spent:
            raise ValueError("Stale checkpoint")
        if any(p.redeliver and p.id not in answers for p in self.waiting):
            raise ValueError("Resubmit the result, do not repeat the operation")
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
            {"format": 3, **_encode(self)},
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
            or data.pop("format") != 3
            or any(
                not isinstance(data.get(k), str) or not data[k]
                for k in ("task_id", "id")
            )
        ):
            raise ValueError("Resolve incompatible checkpoints before upgrading")
        counts = (
            "rounds",
            "calls",
            "proposals",
            "dispatched",
            "reused",
            "repairs",
            "reported_tokens",
        )
        metered = ("tokens", "input_tokens", "output_tokens", "attempts")
        if (
            any(type(data.get(k)) is not int or data[k] < 0 for k in counts)
            or any(
                data[k] is not None and (type(data[k]) is not int or data[k] < 0)
                for k in metered
            )
            or (
                data["tokens"] is not None and data["tokens"] != data["reported_tokens"]
            )
            or type(data["elapsed"]) not in (int, float)
            or not math.isfinite(data["elapsed"])
            or data["elapsed"] < 0
            or type(data["protected_from"]) is not int
            or not 0 <= data["protected_from"] <= len(data["history"])
        ):
            raise ValueError("Invalid checkpoint counters or history boundary")
        ids = [p.get("id") for p in (*data["writes"], *data["waiting"])]
        if any(type(i) is not str or not i for i in ids) or len(ids) != len(set(ids)):
            raise ValueError("Invalid checkpoint operation ID")
        data["budget"] = Budget._load(data["budget"])
        data["writes"] = tuple(
            WriteReceipt(**{**item, "call": ToolCall(**item["call"])})
            for item in data["writes"]
        )
        for receipt in data["writes"]:
            if (
                type(receipt.step) is not int
                or not 0 <= receipt.step < data["rounds"]
                or receipt.status not in ("success", "unknown", "not_executed")
                or (receipt.status == "unknown" and receipt is not data["writes"][-1])
                or type(receipt.index) is not int
                or receipt.index < 0
                or type(receipt.number) is not int
                or not 0 <= receipt.number <= data["calls"]
                or (not data["reconciliation_only"] and receipt.number == 0)
                or type(receipt.dispatched) is not bool
                or (receipt.status == "success" and not receipt.dispatched)
            ):
                raise ValueError("Invalid checkpoint write receipt")
        for key in ("groups", "allowed", "seen", "selected"):
            if data[key] is not None:
                data[key] = frozenset(data[key])
        data["binding"] = tuple(data["binding"])
        data["guards"] = tuple(data["guards"])
        data["operations"] = tuple(ToolCall(**c) for c in data["operations"])
        indices = data.get("indices")
        if (
            not isinstance(indices, list)
            or len(indices) != len(data["operations"])
            or any(type(i) is not int or i < 0 for i in indices)
            or indices != sorted(set(indices))
        ):
            raise ValueError("Invalid original batch positions")
        data["indices"] = tuple(indices)
        bound = [c.id for c in data["operations"]] + [w.call.id for w in data["writes"]]
        if len(set(bound)) != len(bound) or not data["seen"].issuperset(bound):
            raise ValueError("Invalid checkpoint call binding")
        operations = {c.id: c for c in data["operations"]}
        waiting = []
        for p in data["waiting"]:
            item = Pending(
                ToolCall(**p["call"]),
                Wait(**p["wait"]),
                p["id"],
                redeliver=p["redeliver"],
            )
            if (
                type(item.redeliver) is not bool
                or item.redeliver
                and (item.wait.kind != "external" or p["answer"] is not None)
            ):
                raise ValueError("Invalid external result marker")
            if operations.pop(item.call.id, None) != item.call:
                raise ValueError("Mismatched pending operation")
            waiting.append(item if p["answer"] is None else item.respond(p["answer"]))
        data["waiting"] = tuple(waiting)
        data["history"] = _messages(data["history"])
        state = cls(**data)
        if claim(state.scope, state.id) is not True:
            raise ValueError("Stale checkpoint")
        return state

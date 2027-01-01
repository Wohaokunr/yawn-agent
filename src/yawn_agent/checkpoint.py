"""Data-only stops. The host owns authentication and durable single-use claims."""

from __future__ import annotations

import asyncio
import json
import warnings
from dataclasses import dataclass, field, fields, replace
from hashlib import sha256
from itertools import chain
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from .budget import Budget, is_count, validate_usage
from .engine import Totals
from .model import Media, Message, Reply, ToolCall, committed_rows
from .tools import unique_json_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from .budget import SharedBudget
    from .tools import Structured, Tool


def warn_local_tools(bindings: Iterable[tuple[str, str]]) -> None:
    local = dict.fromkeys(name for name, key in bindings if key.startswith("local:"))
    if local:
        warnings.warn(
            f"Tools {', '.join(local)} require the original registration. "
            'Use a stable @tool(version="1") before saving for cross-process recovery.',
            stacklevel=3,
        )


def check_tool_binding(name: str, saved: str, current: str) -> None:
    if not saved or saved != current:
        raise ValueError(
            f"Tool binding changed for {name!r}. Restore the original registration, "
            "version, schema and permissions. For future snapshots set a stable "
            '@tool(version="1") before saving.'
        )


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
    bindings = [tools.get(call.name) for call in operations]
    historical = tools
    if len(catalog) > len(tools):
        historical = {
            tool.spec.name: tool
            for tool in catalog
            if not tool.writes and (allowed is None or tool.spec.name in allowed)
        }
        historical.update(tools)
    bindings.extend(
        historical.get(call.name) for row in history[boundary:] for call in row.calls
    )
    return tuple(tool.binding if tool else "" for tool in bindings)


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


def encode_messages(rows: Iterable[Message]) -> list[dict[str, Any]]:
    """Never persist provider continuations, including those retained by a session."""
    return [
        {
            "role": m.role,
            "text": m.text,
            "call_id": m.call_id,
            "media": [_encode(part) for part in m.media],
            "calls": [_encode(call) for call in m.calls],
        }
        for m in rows
    ]


def decode_messages(rows: list[dict[str, Any]]) -> list[Message]:
    return [
        Message(
            item["role"],
            item["text"],
            media=tuple(Media(**m) for m in item["media"]),
            calls=tuple(ToolCall(**c) for c in item["calls"]),
            call_id=item["call_id"],
        )
        for item in rows
    ]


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


def corrected(waiting: tuple[Pending, ...]) -> tuple[Pending, ...]:
    """Reissue only granted local approvals. External results belong to the host."""
    if not any(p.answer is True for p in waiting):
        return waiting
    return tuple(Pending(p.call, p.wait) if p.answer is True else p for p in waiting)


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
class Checkpoint(Totals):
    """Only the unexecuted suffix can be resumed. No clients, callbacks or provider state."""

    run_id: str
    scope: str
    budget: Budget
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
    selected: frozenset[str] = frozenset()
    contract: str = ""
    indices: tuple[int, ...] = ()
    reconciliation_only: bool = False
    _spent: bool = field(default=False, init=False, compare=False)

    def _bindings(self) -> Iterable[tuple[str, str]]:
        history = (
            call for row in self.history[self.protected_from :] for call in row.calls
        )
        names = (call.name for call in chain(self.operations, history))
        return zip(names, self.binding, strict=True)

    def _check_owner(
        self, scope: str, shared: SharedBudget | None, parent_id: str = ""
    ) -> None:
        """Reject a different owner or an account older than this task's own spend."""
        if (
            self._spent
            or self.reconciliation_only
            or self.scope != scope
            or self.shared_id != (shared.id if shared else "")
            or self.parent_id != parent_id
        ):
            raise ValueError("Missing or mismatched checkpoint")
        if shared is None:
            return
        # Denials and cache hits occupy local positions without a shared charge.
        reserved = sum(p.wait.kind == "external" for p in self.waiting)
        if (
            shared.rounds < self.rounds
            or shared.calls < self.dispatched + reserved
            or (
                shared.tokens is not None
                and (self.tokens is None or shared.tokens < self.reported_tokens)
            )
        ):
            raise ValueError("Shared account predates the checkpoint")

    def _detach(self, external_writes: frozenset[str]) -> Checkpoint | None:
        """Withdraw the transcript and grant, retaining only host operation IDs and costs."""
        if self._spent:
            return None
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
        at = -1 if writes and writes[-1].status == "unknown" else len(writes)
        writes = (*writes[:at], *received, *writes[at:])
        if not writes:
            return None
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

    def _resolved(self, outcome: Literal["success", "not_executed"]) -> Checkpoint:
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
        remaining = dict(answers)
        approved = []
        for pending in self.waiting:
            if pending.id in remaining:
                pending = pending.respond(remaining.pop(pending.id))
            elif pending.redeliver:
                raise ValueError("Resubmit the result, do not repeat the operation")
            approved.append(pending)
        if remaining:
            raise ValueError("Unknown confirmation request")
        return tuple(approved)

    def dumps(self, accept: Callable[[Checkpoint], bool]) -> str:
        """Only store a snapshot if its content is safe for the target store."""
        if self._spent or accept(self) is not True:
            raise ValueError("Snapshot rejected")
        warn_local_tools(self._bindings())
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
        ):
            raise ValueError("Resolve incompatible checkpoints before upgrading")
        validate_usage(data)
        boundary = data["protected_from"]
        if not is_count(boundary) or boundary > len(data["history"]):
            raise ValueError("Invalid checkpoint history boundary")
        ids = [p.get("id") for p in (*data["writes"], *data["waiting"])]
        all_ids = (*ids, data.get("task_id"), data.get("id"))
        if any(type(key) is not str or not key for key in all_ids) or len(
            set(ids)
        ) != len(ids):
            raise ValueError("Invalid checkpoint task or operation ID")
        data["budget"] = Budget.load(data["budget"])
        data["writes"] = tuple(
            WriteReceipt(**{**item, "call": ToolCall(**item["call"])})
            for item in data["writes"]
        )
        first_number = 0 if data["reconciliation_only"] else 1
        for receipt in data["writes"]:
            if (
                not all(map(is_count, (receipt.step, receipt.index, receipt.number)))
                or receipt.step >= data["rounds"]
                or not first_number <= receipt.number <= data["calls"]
                or type(receipt.dispatched) is not bool
                or receipt.status not in ("success", "unknown", "not_executed")
                or (receipt.status == "unknown" and receipt is not data["writes"][-1])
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
            or not all(map(is_count, indices))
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
        data["history"] = tuple(decode_messages(data["history"]))
        state = cls(**data)
        if claim(state.scope, state.id) is not True:
            raise ValueError("Stale checkpoint")
        return state

"""Per-run validation, distinct from a host's own authorization policy."""

from __future__ import annotations

import asyncio
import json
import math
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from hashlib import sha256
from inspect import Parameter, getdoc, isawaitable, iscoroutinefunction, signature
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    ParamSpec,
    TypeVar,
    get_type_hints,
    overload,
)
from uuid import uuid4

from .model import ToolSpec
from .schema import ArgumentError, check_definition, validate
from .typed import binding, default, encode

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from .checkpoint import Wait
    from .engine import AgentRound
    from .model import ToolCall


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Trusted identifiers supplied at dispatch, never exposed as arguments."""

    task_id: str
    run_id: str
    operation_id: str
    step: int = field(default=0, kw_only=True)
    deadline: float | None = field(default=None, kw_only=True)
    _report: Callable[[int, int, str], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    current: Callable[[], Awaitable[bool]] | None = field(
        default=None, repr=False, compare=False
    )

    async def progress(self, done: int, total: int, stage: str) -> None:
        """Report counts and a short, non-sensitive stage code."""
        if (
            type(done) is not int
            or type(total) is not int
            or not 0 <= done <= total
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,23}", stage)
        ):
            raise ValueError("Invalid progress")
        if self._report is not None:
            await self._report(done, total, stage)


@dataclass(frozen=True, slots=True)
class Tool:
    spec: ToolSpec
    execute: Callable[[dict[str, object]], Awaitable[str | ToolOutput]]
    parallel_safe: bool = field(default=False, kw_only=True)
    group: str = field(default="", kw_only=True)
    version: str = field(default="", kw_only=True, compare=False)
    discoverable: bool = field(default=True, kw_only=True)
    writes: bool = field(default=False, kw_only=True)
    confirm: Callable[[Invocation], Wait] | None = field(
        default=None, kw_only=True, repr=False
    )
    _slots: asyncio.Semaphore | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    context: str = field(default="", kw_only=True, repr=False)
    _binding: str = field(init=False, repr=False, compare=False)
    _parameters: dict[str, Any] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.confirm is not None:
            object.__setattr__(self, "writes", True)
        if self.parallel_safe and self.writes:
            raise ValueError("Writes must be serial")
        binding = json.dumps(
            (
                self.spec.name,
                self.version or uuid4().hex,
                self.context,
                self.writes,
                self.group,
                self.confirm is not None,
                self.spec._schema,
            )
        )
        object.__setattr__(self, "_binding", sha256(binding.encode()).hexdigest())
        parameters = {"type": "object", **self.spec.parameters}
        check_definition(parameters, root=True)
        if self.context and (
            self.context in parameters.get("properties", {})
            or parameters.get("additionalProperties") is not False
        ):
            raise ValueError("Context must be hidden from tool arguments")
        object.__setattr__(self, "_parameters", parameters)

    def normalize(self, values: object) -> dict[str, object] | Literal[False]:
        """Validate the original proposal and fill only absent defaults."""
        try:
            return validate(values, self._parameters)
        except ArgumentError:
            return False

    def accepts(self, values: object) -> bool:
        return self.normalize(values) is not False

    def restrict(self, **choices: list[object]) -> Tool:
        """Narrow scalar arguments for both display and dispatch."""
        schema: dict[str, Any] = self.spec.parameters
        for name, values in choices.items():
            prop = schema["properties"][name]
            for value in values:
                try:
                    validate(value, prop)
                except ArgumentError:
                    raise ValueError(f"Cannot widen {name}") from None
            if "default" in prop and prop["default"] not in values:
                raise ValueError(f"Default outside allowed values for {name}")
            prop["enum"] = values
        return replace(
            self, spec=ToolSpec(self.spec.name, self.spec.description, schema)
        )


class OutputError(ValueError):
    """The function returned successfully but its result was not serializable."""


P = ParamSpec("P")
T = TypeVar("T")


async def run_blocking(
    function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Offload synchronous work and join its thread before propagating cancellation."""
    job = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        # A Python thread is not cancellable. Retain the slot until it
        # returns, drain its exception and let the host verify writes.
        while not job.done():
            try:
                await asyncio.wait((job,))
            except asyncio.CancelledError:
                continue
        if not job.cancelled():
            job.exception()
        raise


@overload
def tool(
    function: Callable[..., object],
    *,
    group: str = "",
    version: str | None = None,
    writes: bool = False,
    parallel_safe: bool = False,
    discoverable: bool = True,
    confirm: Callable[[Invocation], Wait] | None = None,
    thread_limit: int | None = None,
) -> Tool: ...


@overload
def tool(
    function: None = None,
    *,
    group: str = "",
    version: str | None = None,
    writes: bool = False,
    parallel_safe: bool = False,
    discoverable: bool = True,
    confirm: Callable[[Invocation], Wait] | None = None,
    thread_limit: int | None = None,
) -> Callable[[Callable[..., object]], Tool]: ...


def tool(
    function: Callable[..., object] | None = None,
    *,
    group: str = "",
    version: str | None = None,
    writes: bool = False,
    parallel_safe: bool = False,
    discoverable: bool = True,
    confirm: Callable[[Invocation], Wait] | None = None,
    thread_limit: int | None = None,
) -> Tool | Callable[[Callable[..., object]], Tool]:
    """Bind a trusted Python function directly or as a configured decorator."""
    if function is None:
        return partial(
            tool,
            group=group,
            version=version,
            writes=writes,
            parallel_safe=parallel_safe,
            discoverable=discoverable,
            confirm=confirm,
            thread_limit=thread_limit,
        )
    if thread_limit is not None and (
        type(thread_limit) is not int
        or thread_limit < 1
        or iscoroutinefunction(function)
    ):
        raise ValueError("Expected a positive thread limit for a synchronous tool")
    props = {}
    required = []
    annotations = get_type_hints(function, include_extras=True)
    decoders = {}
    context = ""
    for name, param in signature(function).parameters.items():
        if param.kind not in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY):
            raise TypeError("Tool parameters must accept named arguments")
        if annotations.get(name) is ToolContext:
            if context or param.default is not Parameter.empty:
                raise TypeError("Expected one injected ToolContext")
            context = name
            continue
        prop, decoders[name] = binding(annotations.get(name))
        props[name] = prop
        if param.default is Parameter.empty:
            required.append(name)
        else:
            prop["default"] = default(param.default)
    spec = ToolSpec(
        function.__name__,
        getdoc(function) or "",
        {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        },
    )

    async def execute(values: dict[str, object]) -> str | ToolOutput:
        args = {}
        for key, value in values.items():
            try:
                args[key] = decoders[key](value) if key != context else value
            except (TypeError, ValueError, OverflowError, RecursionError):
                return ToolOutput(
                    f"Invalid argument $.{key} (construction)", status="invalid"
                )
        if thread_limit:
            result = await run_blocking(function, **args)
        else:
            result = function(**args)
        if isawaitable(result):
            result = await result
        if isinstance(result, (str, ToolOutput)):
            return result
        try:
            return json.dumps(
                result, ensure_ascii=False, allow_nan=False, default=encode
            )
        except (TypeError, ValueError, RecursionError) as exc:
            raise OutputError("Unable to serialize tool output") from exc

    return Tool(
        spec,
        execute,
        group=group,
        version=version or "",
        writes=writes,
        parallel_safe=parallel_safe,
        discoverable=discoverable,
        confirm=confirm,
        _slots=asyncio.Semaphore(thread_limit) if thread_limit else None,
        context=context,
    )


@dataclass(frozen=True, slots=True)
class ToolLimits:
    calls: int = 16
    arguments: int = 65536
    parallel: int = 4

    def __post_init__(self) -> None:
        if type(self.parallel) is not int or self.parallel < 1:
            raise ValueError("Expected a positive parallel read limit")
        if any(type(n) is not int or n < 0 for n in (self.calls, self.arguments)):
            raise ValueError("Tool limits must be nonnegative integers")


class InvalidToolCall(ValueError):
    """The batch was rejected before invoking any handler."""

    def __init__(self, index: int):
        super().__init__(f"Invalid tool call at index {index}")
        self.index = index


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("Duplicate JSON field")
        fields[name] = value
    return fields


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite number")
    return number


def parse_arguments(raw: str) -> dict[str, object]:
    """Reject ambiguous inputs and preserve parse detail for callers that can repair a request."""
    value = json.loads(
        raw,
        object_pairs_hook=unique_json_fields,
        parse_constant=_finite,
        parse_float=_finite,
    )
    if not isinstance(value, dict):
        raise TypeError("Tool arguments must be an object")
    return value


@lru_cache(maxsize=64)
def _shape(result: type) -> tuple[dict[str, Any], Callable[[Any], Any], str]:
    # Only the static dataclass contract is reusable. Never capture a validator,
    # a user value or a turn's repair instructions in this cache.
    schema, decode = binding(result)
    check_definition(schema, root=True)
    prompt = "Return only a JSON object matching this schema in your final answer. "
    return (
        schema,
        decode,
        prompt
        + json.dumps(
            schema, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ),
    )


@dataclass(frozen=True)
class Structured(Generic[T]):
    """Require a JSON object with a trusted dataclass shape and optional evidence check."""

    result: type[T]
    validate: Callable[[T], bool | str] | None = None
    repairs: int = 1
    rules: Mapping[str, tuple[str, str]] = field(
        default_factory=dict, kw_only=True, repr=False, hash=False
    )
    instructions: str = field(init=False, repr=False)
    _schema: dict[str, Any] = field(init=False, repr=False, compare=False)
    _decode: Callable[[Any], T] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.repairs) is not int or self.repairs < 0:
            raise ValueError("Expected a nonnegative repair limit")
        schema, decode, instructions = _shape(self.result)
        object.__setattr__(self, "_schema", schema)
        object.__setattr__(self, "_decode", decode)
        object.__setattr__(self, "instructions", instructions)
        rules = {}
        for code, (path, hint) in self.rules.items():
            if not (
                re.fullmatch(r"[a-z][a-z0-9_]{0,47}", code)
                and re.fullmatch(r"\$(?:\.\w+|\[\d+\])*", path)
                and 0 < len(hint) <= 256
                and hint.isprintable()
            ):
                raise ValueError("Invalid output rule")
            rules[code] = (path, hint)
        object.__setattr__(self, "rules", MappingProxyType(rules))

    def parse(self, text: str) -> T:
        try:
            obj = parse_arguments(text)
        except (TypeError, ValueError, RecursionError):
            raise ArgumentError("$", "json_object", None) from None
        try:
            data = validate(obj, self._schema)
        except ArgumentError as exc:
            raise ArgumentError(exc.field, exc.rule, None) from None
        try:
            result = self._decode(data)
            verdict = self.validate(result) if self.validate is not None else True
        except (ValueError, TypeError, OverflowError):
            raise ArgumentError("$", "validation", None) from None
        if verdict is True:
            return result
        if type(verdict) is str and verdict in self.rules:
            path, hint = self.rules[verdict]
            raise ArgumentError(path, verdict, None, hint=hint)
        raise ArgumentError("$", "validation", None)


def decode_arguments(raw: str) -> dict[str, object] | None:
    try:
        return parse_arguments(raw)
    except (ValueError, RecursionError, TypeError):
        return None


def parse_batch(calls: tuple[ToolCall, ...]) -> tuple[dict[str, object], ...]:
    """Parse a complete batch or report the first bad index without logging input."""
    arguments = []
    for index, call in enumerate(calls):
        values = decode_arguments(call.arguments)
        if values is None:
            raise InvalidToolCall(index)
        arguments.append(values)
    return tuple(arguments)


def accept_calls(
    calls: tuple[ToolCall, ...], seen: set[str], limits: ToolLimits
) -> bool:
    """Never execute part of a batch with a malformed or reused correlation id."""
    if len(calls) > limits.calls:
        return False
    ids: set[str] = set()
    for call in calls:
        if (
            not isinstance(call.id, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", call.id)
            or call.id in seen
            or call.id in ids
            or not isinstance(call.name, str)
            or not call.name.strip()
            or not isinstance(call.arguments, str)
            or len(call.arguments) > limits.arguments
        ):
            return False
        ids.add(call.id)
    seen.update(ids)
    return True


@dataclass(frozen=True, slots=True)
class Invocation:
    """One validated call, with its position in the current run and batch."""

    call: ToolCall
    arguments: dict[str, object] = field(repr=False)
    step: AgentRound
    index: int
    number: int
    preamble: str = field(default="", repr=False)
    raw_arguments: dict[str, object] = field(default_factory=dict, repr=False)
    operation_id: str = ""


@dataclass(frozen=True, slots=True)
class CallCheck:
    call: ToolCall
    arguments: dict[str, object] | None = field(default=None, repr=False)
    visible: bool | None = None
    schema: str = "unchecked"
    permission: str = "unchecked"
    reason: str = "unchecked"
    rejection: ToolOutput | None = field(default=None, repr=False)

    @property
    def ready(self) -> bool:
        """Only static readiness. The live permission check still has to pass."""
        return self.reason == "ready"


@dataclass(frozen=True, slots=True)
class ToolOutput:
    content: str = field(repr=False)
    stop: bool = False
    cacheable: bool = True
    status: Literal[
        "success", "failed", "invalid", "denied", "cancelled", "interrupted", "unknown"
    ] = "success"
    retryable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.content, str):
            raise TypeError("Tool output must be text")
        if self.status != "success":
            object.__setattr__(self, "cacheable", False)
        if self.status in {"unknown", "cancelled", "interrupted"}:
            object.__setattr__(self, "retryable", False)
            object.__setattr__(self, "stop", True)


def call_key(name: str, arguments: dict[str, object]) -> str:
    """Canonical key for a host-selected, repeatable operation."""
    return (
        name
        + ":"
        + json.dumps(arguments, sort_keys=True, ensure_ascii=False, allow_nan=False)
    )


@dataclass(frozen=True, slots=True)
class ReadCache:
    """A missing key invalidates earlier reads. Only successful reads are reusable."""

    key: Callable[[str, dict[str, object]], str | None]
    duplicate: Callable[[int], str]


class WriteInProgress(RuntimeError):
    """The same operation is already in progress within this ledger."""


@dataclass(slots=True)
class WriteLedger:
    """Claim a canonical key before awaiting a side effect. Keep only settled outcomes."""

    _running: set[str] = field(default_factory=set, init=False, repr=False)
    _outcomes: dict[str, dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )

    def claim(self, key: str) -> dict[str, Any] | None:
        if key in self._running:
            raise WriteInProgress
        if key in self._outcomes:
            return deepcopy(self._outcomes[key])
        self._running.add(key)
        return None

    def record(self, key: str, outcome: dict[str, Any]) -> None:
        if key not in self._running:
            raise ValueError("Unclaimed write")
        self._outcomes[key] = deepcopy(outcome)

    def release(self, key: str) -> None:
        self._running.discard(key)

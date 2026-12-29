"""Stable text history windows and bounded tool context. No process-wide storage."""

from __future__ import annotations

import hashlib
from array import array
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .model import Message, committed_rows

if TYPE_CHECKING:
    from collections.abc import Sequence


def _fingerprint(item: dict[str, Any]) -> str:
    raw = f"{item.get('role')}\x00{item.get('content')}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]


ANCHOR_SPAN = 3


def _anchor_key(items: list[dict[str, Any]], index: int) -> str:
    """锚点 = 起点起连续三条的指纹（“嗯”“好”这类短句单独一条很容易重复）。"""

    return ":".join(
        _fingerprint(items[position])
        for position in range(index, min(index + ANCHOR_SPAN, len(items)))
    )


def clip_message(text: str, limit: int, *, marker: str = "…") -> str:
    """超长消息只留头尾（头 2/3、尾 1/3）；同一条输入永远裁成同样的结果。"""

    value = str(text or "")
    if limit <= 0 or len(value) <= limit:
        return value
    head = (limit * 2) // 3
    tail = limit - head
    omitted = len(value) - head - tail
    return value[:head] + marker.format(n=omitted) + value[-tail:]


@dataclass(slots=True)
class Window:
    messages: list[dict[str, str]]
    start: int
    moved: bool
    reason: str
    chars: int
    dropped: int = 0
    anchor: tuple[str, int] | None = None


def _fit_start(sizes: list[int], budget: int, max_count: int) -> int:
    """从新往旧装，返回在字符与条数预算内的最早起点（至少保留最后一条）。"""

    used = 0
    start = len(sizes)
    for index in range(len(sizes) - 1, -1, -1):
        if start < len(sizes) and (
            used + sizes[index] > budget or len(sizes) - index > max_count
        ):
            break
        used += sizes[index]
        start = index
    return start


def _user_start(items: list[dict[str, Any]], start: int) -> int:
    while start < len(items) - 1 and items[start].get("role") != "user":
        start += 1
    return start


def anchored_window(
    history: list[dict[str, Any]],
    *,
    previous: tuple[str, int] | None = None,
    marker: str = "…",
    budget: int,
    max_count: int,
    drop_ratio: float = 0.4,
    message_chars: int = 1500,
) -> Window:
    """Select a stable, user-led window of text turns. Store the anchor by session."""
    items: list[dict[str, str]] = []
    last = len(history) - 1
    for index, item in enumerate(history):
        content = str(item.get("content") or "")
        if index != last:
            content = clip_message(content, message_chars, marker=marker)
        items.append({"role": str(item.get("role")), "content": content})
    if not items:
        return Window([], 0, moved=False, reason="empty", chars=0)
    sizes = [len(item["content"]) for item in items]
    budget = max(int(budget), 1)
    max_count = max(int(max_count), 2)
    start: int | None = None
    reason = "fresh"
    if previous is not None:
        key, tail = previous
        # Prefer an extended history over an identical suffix of repeated turns.
        for strict in (True, False):
            for index in range(len(items) - 1, -1, -1):
                distance = len(items) - index
                if (distance > tail if strict else distance == tail) and _anchor_key(
                    items, index
                ) == key:
                    start = index
                    break
            if start is not None:
                break
        if start is None:
            reason = "anchor_gone"
        elif sum(sizes[start:]) > budget or len(items) - start > max_count:
            reason = "over_budget"
            start = None
        else:
            reason = "kept"
    moved = start is None
    if start is None:
        if reason != "over_budget":
            # 第一次 / 重启后 / 换了新对话：按满预算装。
            start = _fit_start(sizes, budget, max_count)
        else:
            # 一次挪一大块：留出 drop_ratio 的余量，接下来很多轮起点都不用动。
            keep = 1.0 - min(max(float(drop_ratio), 0.2), 0.8)
            start = _fit_start(sizes, int(budget * keep), max(int(max_count * keep), 2))
    start = _user_start(items, start)
    kept = items[start:]
    if kept and kept[0]["role"] != "user":
        kept = []
    return Window(
        kept,
        start,
        moved,
        reason,
        sum(len(item["content"]) for item in kept),
        dropped=start,
        anchor=(_anchor_key(items, start), len(items) - start) if kept else None,
    )


def compact_tools(
    history: list[dict[str, Any]],
    *,
    budget: int,
    keep_recent: int,
    shorten: Callable[[str], str],
    on_compact: Callable[[set[str]], None] | None = None,
) -> int:
    """Replace shortened rows, discard stale replay and notify the read cache."""
    if budget < 0 or keep_recent < 0:
        raise ValueError("Negative context budget")
    # Large tool arguments (code, documents) also consume the context window.
    size = sum(
        len(str(item.get("content") or ""))
        + sum(
            len((call.get("function") or {}).get("arguments") or "")
            for call in item.get("tool_calls") or ()
        )
        for item in history
    )
    if size <= budget:
        return 0
    changed = 0
    compacted: set[str] = set()
    for index in range(len(history) - keep_recent):
        item = history[index]
        if item.get("role") != "tool":
            continue
        content = str(item.get("content") or "")
        short = shorten(content)
        if len(short) >= len(content):
            continue
        if not changed:
            # Native assistant dict subclasses can carry opaque replay state
            # for a prefix that no longer matches. Keep only their public data.
            for later in range(index + 1, len(history)):
                row = history[later]
                if type(row) is not dict and row.get("role") == "assistant":
                    history[later] = dict(row)
        history[index] = {**item, "content": short}
        if isinstance(call_id := item.get("tool_call_id"), str):
            compacted.add(call_id)
        size -= len(content) - len(short)
        changed += 1
        if size <= budget // 2:
            break
    if compacted and on_compact is not None:
        on_compact(compacted)
    return changed


class ContextOverflow(ValueError):
    """The model view cannot preserve its required inputs within the window."""


def _chars(message: Message) -> int:
    size = len(message.text) + len(message.call_id)
    for call in message.calls:
        size += len(call.id) + len(call.name) + len(call.arguments)
    for media in message.media:
        size += len(media.source) + len(media.format)
    return size


def _units(
    messages: Sequence[Message], boundary: int, *, committed: bool = False
) -> tuple[list[list[int]], list[range]]:
    """Find whole history turns and settled tool exchanges in one pass."""
    turns: list[list[int]] = []
    batches: list[range] = []
    turn: list[int] = []
    index = 0
    while index < len(messages):
        item = messages[index]
        if item.role in {"system", "developer"}:
            index += 1
            continue
        if item.role == "tool":
            raise ContextOverflow("Unpaired tool result")
        if (
            item.role == "user"
            and turn
            and (index == boundary or messages[turn[-1]].role != "user")
        ):
            if turn[-1] < boundary:
                turns.append(turn)
            turn = []
        turn.append(index)
        end = index + 1
        if item.calls:
            pending = {call.id for call in item.calls}
            if (
                item.role != "assistant"
                or "" in pending
                or len(pending) != len(item.calls)
            ):
                raise ContextOverflow("Invalid tool batch")
            while end < len(messages) and messages[end].role == "tool":
                call_id = messages[end].call_id
                if call_id not in pending:
                    raise ContextOverflow("Unpaired tool result")
                pending.remove(call_id)
                end += 1
            if pending:
                # Never move a split across an outstanding request.
                boundary = min(boundary, index)
            else:
                batches.append(range(index, end))
            turn.extend(range(index + 1, end))
        index = end
    # The last turn may itself be the active request (e.g. run with no new input).
    if committed and turn and turn[-1] < boundary:
        turns.append(turn)
    return turns, batches


def retain_history(messages: list[Message], chars: int) -> list[Message]:
    """Keep a suffix of complete turns on successful commit.

    The opt-in limit covers conversation data, including attachments and calls.
    Fixed instructions and any unfinished exchange are exempt. A turn larger
    than the entire limit is dropped as a unit, never split or summarized.
    """
    turns, _ = _units(messages, len(messages), committed=True)
    for turn in reversed(turns):
        chars -= sum(max(1, _chars(messages[i])) for i in turn)
        if chars < 0:
            return [
                replace(row, continuation=None) if row.continuation is not None else row
                for i, row in enumerate(messages)
                if i > turn[-1] or row.role in {"system", "developer"}
            ]
    return messages


def _edit(method: Callable[..., Any]) -> Any:
    """Host list edits invalidate derived offsets, including same-size replacements."""

    def edit(rows: _History, *args: Any, **kwargs: Any) -> Any:
        rows._ends = None
        return method(rows, *args, **kwargs)

    return edit


class _History(list[Message]):
    """Session-owned list. One compact cumulative character offset per row."""

    __slots__ = ("_ends", "_special")

    def __init__(self) -> None:
        super().__init__()
        self._ends: array[int] | None = array("Q", [0])
        self._special = 0

    __setitem__ = _edit(list.__setitem__)
    __delitem__ = _edit(list.__delitem__)
    __iadd__ = _edit(list.__iadd__)
    __imul__ = _edit(list.__imul__)
    append = _edit(list.append)
    insert = _edit(list.insert)
    extend = _edit(list.extend)
    remove = _edit(list.remove)
    reverse = _edit(list.reverse)
    pop = _edit(list.pop)
    sort = _edit(list.sort)
    clear = _edit(list.clear)

    def commit(
        self,
        pending: list[Message],
        limit: int | None,
        reset: bool,
        *,
        retain_continuations: bool,
    ) -> None:
        # Rebuild once after a host edit or a checkpoint restore. Appending
        # ordinary messages validates only the new, fully paired exchange.
        ends = self._ends
        if reset or ends is None:
            if not reset:
                pending = [*self, *pending]
            reset = True
            ends = array("Q", [0])
        if not retain_continuations:
            pending = committed_rows(pending)
        special = 0 if reset else self._special
        if any(m.calls or m.role == "tool" for m in pending):
            turns, _ = _units(pending, len(pending), committed=True)
            if not turns or turns[-1][-1] != len(pending) - 1:
                # Unfinished exchanges must stay intact across appends.
                rows = pending if reset else [*self, *pending]
                self[:] = retain_history(rows, limit) if limit else rows
                return

        self._ends = None  # Never reuse partially extended offsets after an error.
        cost = ends[-1]
        for m in pending:
            size = _chars(m)
            pinned = m.role in ("system", "developer")
            if not pinned:
                cost += max(1, size)
            ends.append(cost)
            if pinned or m.continuation is not None:
                special = -1  # Non-contiguous retention or opaque replay state.
            elif special != -1 and (not size or m.calls or m.role == "tool"):
                special = cost

        if reset:
            list.clear(self)
        list.extend(self, pending)
        self._ends, self._special = ends, special
        if limit and cost - ends[0] > limit:
            if special == -1:
                self[:] = retain_history(self, limit)
                return
            first = self._boundary(ends, limit)
            list.__delitem__(self, slice(first))
            del ends[:first]

    def _boundary(self, ends: array[int], available: int) -> int:
        # Round a partial fit forward to the next turn. Consecutive user
        # messages (e.g. announcements followed by a prompt) stay together.
        first = bisect_left(ends, ends[-1] - available)
        while 0 < first < len(self) and (
            self[first].role != "user" or self[first - 1].role == "user"
        ):
            first += 1
        return first

    def start(self, available: int) -> int | None:
        """Exact window for a user-led request following ordinary nonempty history."""
        ends = self._ends
        if ends is None or not 0 <= self._special <= ends[0] or available < 0:
            return None
        return self._boundary(ends, available)


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return clip_message(text, limit - 1) if limit > 1 else "…"


@dataclass(frozen=True, slots=True)
class ContextWindow:
    """Bound visible characters, including call arguments and media references.

    The host owns the full transcript and permission state. The optional summary
    receives only evicted messages without attachments or private continuations.
    """

    chars: int
    tool_chars: int = 4000
    summarize: Callable[[tuple[Message, ...]], str] | None = None

    def __post_init__(self) -> None:
        if any(type(n) is not int or n <= 0 for n in (self.chars, self.tool_chars)):
            raise ValueError("Context limits must be positive integers")

    def fit(
        self, messages: tuple[Message, ...], *, protected_from: int
    ) -> tuple[Message, ...]:
        """Keep current inputs, instructions, unfinished batches and latest exchange."""
        if type(protected_from) is not int or not 0 <= protected_from <= len(messages):
            raise ValueError("Invalid context boundary")
        turns, batches = _units(messages, protected_from)
        sizes = list(map(_chars, messages))
        total = sum(sizes)
        if not batches and total <= self.chars:
            return messages
        rows = list(messages)

        def shrink(index: int, limit: int) -> None:
            nonlocal total
            item = rows[index]
            if len(item.text) > limit:
                text = _shorten(item.text, limit)
                rows[index] = replace(item, text=text, continuation=None)
                delta = len(item.text) - len(text)
                total -= delta
                sizes[index] -= delta

        for batch in batches:
            for index in batch[1:]:
                shrink(index, self.tool_chars)
        removed = bytearray(len(rows))
        for unit in (*turns, *batches[:-1]):
            if total <= self.chars:
                break
            if not removed[unit[0]]:
                for i in unit:
                    total -= sizes[i]
                    removed[i] = 1
        if total > self.chars and batches:
            for index in batches[-1][1:]:
                if total <= self.chars or removed[index]:
                    break
                shrink(index, max(1, len(rows[index].text) - (total - self.chars)))
        if total > self.chars:
            raise ContextOverflow("Required messages exceed the character limit")
        evicted = any(removed)
        if not evicted and all(a is b for a, b in zip(rows, messages)):
            return messages

        summary = None
        marker = "[history] "
        space = self.chars - total - len(marker)
        if evicted and self.summarize and space > 0:
            history = tuple(
                replace(row, media=(), continuation=None)
                for i, row in enumerate(rows)
                if removed[i]
            )
            text = self.summarize(history).strip()
            if text:
                summary = Message("assistant", marker + _shorten(text, space))

        result = []
        changed = False
        for i, item in enumerate(rows):
            if removed[i]:
                if summary is not None:
                    result.append(summary)
                    summary = None
                changed = True
                continue
            changed |= item is not messages[i]
            if changed and item.continuation is not None:
                item = replace(item, continuation=None)
            result.append(item)
        return tuple(result)

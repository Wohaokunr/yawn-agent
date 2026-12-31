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
    if not history:
        return Window([], 0, moved=False, reason="empty", chars=0)
    budget = max(int(budget), 1)
    max_count = max(int(max_count), 2)
    count = len(history)
    offset = max(0, count - max_count)

    def row(index: int) -> dict[str, str]:
        item = history[index]
        content = str(item.get("content") or "")
        if index != count - 1:
            content = clip_message(content, message_chars, marker=marker)
        return {"role": str(item.get("role")), "content": content}

    # No valid window can include more than max_count rows. Older data
    # matters only when distinguishing a lost anchor from a full window.
    items = [row(i) for i in range(offset, count)]
    sizes = [len(item["content"]) for item in items]
    start = None
    reason = "fresh"
    if previous is not None:
        key, tail = previous
        first = key.partition(":")[0]

        # Prefer an extended history over an identical suffix of repeated turns.
        def matches(index: int) -> bool:
            if index >= offset:
                return _anchor_key(items, index - offset) == key
            if _fingerprint(row(index)) != first:
                return False
            return (
                ":".join(
                    _fingerprint(row(i))
                    for i in range(index, min(count, index + ANCHOR_SPAN))
                )
                == key
            )

        for index in range(min(count, count - tail) - 1, -1, -1):
            if matches(index):
                start = index - offset
                break
        if start is None and 0 < tail <= count and matches(count - tail):
            start = count - tail - offset
        if start is None:
            reason = "anchor_gone"
        elif start < 0 or sum(sizes[start:]) > budget:
            reason = "over_budget"
            start = None
        else:
            reason = "kept"
    moved = start is None
    if start is None:
        if reason == "over_budget":
            keep = 1.0 - min(max(float(drop_ratio), 0.2), 0.8)
            budget = int(budget * keep)
            max_count = max(int(max_count * keep), 2)
        start = _fit_start(sizes, budget, max_count)
    start = _user_start(items, start)
    kept = items[start:] if items[start]["role"] == "user" else []
    return Window(
        kept,
        offset + start,
        moved,
        reason,
        sum(sizes[start:]) if kept else 0,
        dropped=offset + start,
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


def _row_cost(message: Message) -> tuple[int, int]:
    """Retention charges at least one character. A model view can charge zero."""
    size = _chars(message)
    return max(1, size), size


def retain_history(messages: list[Message], chars: int) -> list[Message]:
    """Keep a suffix of complete turns on successful commit.

    The opt-in limit covers conversation data, including attachments and calls.
    Fixed instructions and any unfinished exchange are exempt. A turn larger
    than the entire limit is dropped as a unit, never split or summarized.
    """
    turns, _ = _units(messages, len(messages), committed=True)
    for turn in reversed(turns):
        chars -= sum(_row_cost(messages[i])[0] for i in turn)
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
        rows._pins = []
        return method(rows, *args, **kwargs)

    return edit


class _History(list[Message]):
    """Session-owned list. One compact cumulative character offset per row."""

    __slots__ = ("_ends", "_opaque", "_pins", "_special", "_tool_chars")

    def __init__(self) -> None:
        super().__init__()
        self._ends: array[int] | None = array("Q", [0])
        self._pins: list[int] = []
        self._opaque = False
        self._special = 0
        self._tool_chars = 0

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

    def truncate(self, first: int) -> None:
        """Undo a tentative append without invalidating the unchanged prefix."""
        list.__delitem__(self, slice(first, None))
        if self._ends is not None:
            del self._ends[first + 1 :]
            del self._pins[bisect_left(self._pins, first) :]
            # Conservative hints only. A removed exception can at most trigger
            # a local check within the visible suffix, never a prefix rescan.
            self._special = min(self._special, self._ends[-1])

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
        notice = len(pending) == 1 and pending[0].role == "user"
        ends = self._ends
        if reset or ends is None:
            if not reset:
                pending = [*self, *pending]
            reset = True
            ends = array("Q", [0])
        if not retain_continuations:
            pending = committed_rows(pending)
        if any(m.calls or m.role == "tool" for m in pending):
            turns, _ = _units(pending, len(pending), committed=True)
            if not turns or any(
                pending[i].role not in ("system", "developer")
                for i in range(turns[-1][-1] + 1, len(pending))
            ):
                # A later append may complete the outstanding exchange.
                rows = pending if reset else [*self, *pending]
                self[:] = retain_history(rows, limit) if limit else rows
                return

        self._ends = None  # Never reuse partially extended offsets after an error.
        if reset:
            self._pins.clear()
            self._special = 0
            self._opaque = False
        cost = ends[-1]
        for m in pending:
            if m.role in ("system", "developer"):
                self._pins.append(len(ends) - 1)
            else:
                retained, size = _row_cost(m)
                cost += retained
                if retained != size or (
                    m.role == "tool" and len(m.text) > self._tool_chars
                ):
                    self._special = cost
            ends.append(cost)
            if m.continuation is not None:
                self._opaque = True

        if reset:
            list.clear(self)
        list.extend(self, pending)
        self._ends = ends
        if limit and cost - ends[0] > limit:
            first = self._boundary(bisect_left(ends, cost - limit))
            # A separately committed notice is complete by itself. Do not
            # evict it together with an older chain of consecutive user rows.
            if notice and first == len(self) and _row_cost(self[-1])[0] <= limit:
                first -= 1
            if self._pins:
                pinned = self._before(first)
                list.__setitem__(self, slice(first), pinned)
                ends[:first] = array("Q", [ends[first]]) * len(pinned)
                self._pins = list(range(len(pinned))) + [
                    i - first + len(pinned) for i in self._pins if i >= first
                ]
            else:
                list.__delitem__(self, slice(first))
                del ends[:first]
            if self._opaque:
                list.__setitem__(self, slice(None), committed_rows(self))
                self._opaque = False

    def _before(self, first: int) -> list[Message]:
        return [self[i] for i in self._pins if i < first]

    def _boundary(self, first: int) -> int:
        # Pinned messages do not separate consecutive user inputs.
        while 0 < first < len(self):
            if self[first].role == "user":
                prev = first - 1
                while prev >= 0 and self[prev].role in ("system", "developer"):
                    prev -= 1
                if prev < 0 or self[prev].role != "user":
                    break
            first += 1
        return first

    def start(self, available: int) -> tuple[int, bool]:
        """Complete suffix and whether its tool rows need local clipping."""
        ends = self._ends
        assert ends is not None
        if self._pins:
            available -= sum(_chars(self[i]) for i in self._pins)
        if available < 0:
            return (0 if len(self) == len(self._pins) else len(self)), True
        minimum = ends[-1] - available
        if self._special <= ends[0] or self._special < minimum:
            return self._boundary(bisect_left(ends, minimum)), False

        # Only near a zero-cost row or oversized tool do the two counts differ.
        # Walk back to the first non-fitting row, never into the older prefix.
        clip = False
        first = len(self)
        while first:
            row = self[first - 1]
            if row.role not in ("system", "developer"):
                cost = _chars(row)
                if row.role == "tool" and len(row.text) > self._tool_chars:
                    cost -= len(row.text) - self._tool_chars
                    clip = True
                available -= cost
                if available < 0:
                    break
            first -= 1
        return self._boundary(first), clip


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

    def _select(
        self,
        prefix: tuple[Message, ...],
        history: Sequence[Message],
        tail: tuple[Message, ...],
        resumed: int | None,
    ) -> tuple[tuple[Message, ...], bool]:
        """Select committed turns separately from the active, protected input."""
        changed = False
        if isinstance(history, _History):
            if self.tool_chars < history._tool_chars:
                history._ends = None
            history._tool_chars = self.tool_chars
        if (
            isinstance(history, _History)
            and history._ends is not None
            and not self.summarize
            and tail
            and tail[0].role == "user"
        ):
            savings = 0
            if any(m.calls or m.role == "tool" for m in tail):
                _, batches = _units(tail, 0)
                savings = sum(
                    max(0, len(tail[i].text) - self.tool_chars)
                    for batch in batches
                    for i in batch[1:]
                )
            available = self.chars - sum(map(_chars, prefix + tail)) + savings
            first, clip = history.start(available)
            if first:
                rows = history[first:]
                if history._pins:
                    rows[:0] = history._before(first)
                if history._opaque:
                    # A continuation is only valid before the first removed row.
                    cut = next(
                        i
                        for i in range(first)
                        if history[i].role not in ("system", "developer")
                    )
                    rows[cut:] = committed_rows(rows[cut:])
                if any(m.continuation is not None for m in tail):
                    tail = tuple(committed_rows(tail))
                history = rows
                changed = True
            if not clip and not savings:
                return (*prefix, *history, *tail), changed

        messages = (*prefix, *history, *tail)
        selected = self.fit(
            messages,
            protected_from=len(prefix) + (len(history) if resumed is None else resumed),
        )
        return selected, changed or selected is not messages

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
                if row.media or row.continuation is not None
                else row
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


def evicted_reads(pending: list[Message], visible: tuple[Message, ...]) -> set[str]:
    """Call IDs may repeat across tasks. Only exact, unshortened rows count."""
    retained = {id(m) for m in visible if m.role == "tool"}
    return {m.call_id for m in pending if m.role == "tool" and id(m) not in retained}

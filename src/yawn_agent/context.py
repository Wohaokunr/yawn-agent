"""Stable text history windows and bounded tool context. No process-wide storage."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable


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
    """Replace shortened rows and report affected call IDs to the read cache."""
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

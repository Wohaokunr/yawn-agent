"""Compare the native chat anchor on a long, appending host transcript."""

import json
import statistics
import sys
import time
import tracemalloc

from yawn_agent import anchored_window

rows = [
    {"role": "assistant" if i % 2 else "user", "content": str(i) + "x" * 64}
    for i in range(20000)
]


def measure(anchor: tuple[str, int] | None, count: int):
    samples = []
    for _ in range(count):
        start = time.perf_counter_ns()
        window = anchored_window(rows, previous=anchor, budget=8000, max_count=100)
        samples.append(time.perf_counter_ns() - start)
    tracemalloc.start()
    window = anchored_window(rows, previous=anchor, budget=8000, max_count=100)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return {
        "samples_ns": samples,
        "median_ns": statistics.median(samples),
        "peak_bytes": peak,
        "reason": window.reason,
        "start": window.start,
        "chars": window.chars,
        "anchor": window.anchor,
    }


if __name__ == "__main__":
    added = anchored_window(rows[:-2], budget=8000, max_count=100).anchor
    same = anchored_window(rows, budget=8000, max_count=100).anchor
    print(
        json.dumps(
            {
                "python": sys.version,
                "added": measure(added, 100),
                "same": measure(same, 12),
                "missing": measure(("missing", 100), 12),
            }
        )
    )

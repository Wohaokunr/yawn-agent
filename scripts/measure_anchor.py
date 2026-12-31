"""Compare the native chat anchor on a long, appending host transcript."""

import json
import statistics
import sys
import time
import tracemalloc

from yawn_agent import anchored_window

rows = [
    dict(role="assistant" if i % 2 else "user", content=str(i) + "x" * 64)
    for i in range(20000)
]
params = dict(budget=8000, max_count=100)
anchor = anchored_window(rows[:-2], **params).anchor
samples = []
for _ in range(100):
    start = time.perf_counter_ns()
    window = anchored_window(rows, previous=anchor, **params)
    samples.append(time.perf_counter_ns() - start)
tracemalloc.start()
window = anchored_window(rows, previous=anchor, **params)
print(
    json.dumps(
        dict(
            python=sys.version,
            samples_ns=samples,
            median_ns=statistics.median(samples),
            peak_bytes=tracemalloc.get_traced_memory()[1],
            reason=window.reason,
            start=window.start,
            chars=window.chars,
            anchor=window.anchor,
        )
    )
)

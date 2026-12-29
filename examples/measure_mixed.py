"""Offline indexed-history differential benchmark, run with -I SOURCE_ROOT."""

import asyncio
import gc
import json
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter_ns as clock


async def run(root):
    src = root.resolve() / "src"
    sys.path.insert(0, str(src))
    import yawn_agent as ya
    from yawn_agent.context import _chars

    assert Path(ya.__file__).resolve().is_relative_to(src)
    M, C = ya.Message, ya.ToolCall
    read_call = C("x", "read", "{}")
    final = M("assistant", "ok")
    pair = [M("assistant", "", calls=(read_call,)), M("tool", "data", call_id="x")]
    tool_seed = [
        M("user", "q"),
        M("assistant", "", calls=(C("x", "r", "{}"),)),
        M("tool", "123456", call_id="x"),
        final,
    ]
    plain_seed = [M("user", "first"), final, M("user", "again"), final]
    assert sum(map(_chars, tool_seed)) == sum(map(_chars, plain_seed)) == 14

    async def workload(mode, n, *, cap=None, memory=False):
        calls = tools = chars = body = 0
        seen = []
        mixed = mode == "mixed"
        media = (ya.Media("file", "report.txt", "text"),) if mode == "fixed" else ()
        pins = [M("system", "rules"), M("developer", "private")] if media else []
        exchange = pair if mixed else []

        class Model:
            async def complete(self, request):
                nonlocal calls
                calls += 1
                seen.append(request.messages)
                if mixed and request.messages[-1].role == "user":
                    return ya.Reply(tool_calls=(read_call,), tokens=3)
                return ya.Reply("ok", tokens=3)

        def read():
            nonlocal tools
            tools += 1
            return "data"

        s = ya.Agent(
            Model(), [ya.tool(read)] if mixed else (), window=ya.ContextWindow(1400)
        ).session(history_chars=cap)
        s.messages.extend(pins or (tool_seed if mode == "early" else plain_seed))
        history = []
        samples = []
        result = {}
        warm = 110
        out = actual = None
        for index in range(-warm, n):
            prompt = M("user", f"request {(index + warm) % 10000:04d}", media)
            t = clock()
            out = await s.run(prompt)
            elapsed = clock() - t
            assert (
                out.text == "ok"
                and out.rounds == 1 + mixed
                and out.tokens == 3 * out.rounds
            )
            if index == 0:
                calls -= warm * out.rounds
                tools -= warm * mixed
            if index >= 0:
                if not memory:
                    samples.append(elapsed)
                assert len(seen) == out.rounds
                for i, actual in enumerate(seen):
                    current = [prompt] + (exchange if i else [])
                    left = 1400 - sum(map(_chars, pins + current))
                    unit = [prompt, *exchange, final]
                    count = left // sum(map(_chars, unit)) * len(unit)
                    assert actual == (*pins, *history[-count:], *current), (
                        mode,
                        index,
                        i,
                    )
                    chars += sum(map(_chars, actual))
                    body += sum(len(m.text) for m in actual)
            seen.clear()
            history.extend([prompt, *exchange, final])
            del history[:-250]
            if not memory and index + 1 in (100, 1000, 10000):
                seq = sorted(samples)
                size = len(seq)
                assert calls == size * out.rounds and tools == size * mixed
                result[size] = dict(
                    ms=round(sum(seq) / 1e6, 4),
                    mean_us=round(sum(seq) / size / 1e3, 3),
                    first100_ms=round(sum(samples[:100]) / 1e6, 4),
                    last100_ms=round(sum(samples[-100:]) / 1e6, 4),
                    **{
                        f"p{p}_us": seq[(p * size - 1) // 100] / 1e3
                        for p in (50, 95, 99)
                    },
                    chars=chars,
                    text_chars=body,
                    calls=calls,
                    tools=tools,
                    tokens=3 * calls,
                    retained=len(s.messages),
                )
        if memory:
            del history, seen, out, actual
            gc.collect()
            held, peak = tracemalloc.get_traced_memory()
            return {"held": held, "peak": peak}
        return result

    stats = {}
    for mode, cap in (
        ("plain", None),
        ("early", None),
        ("fixed", None),
        ("mixed", 2800),
        ("mixed", None),
    ):
        label = f"{mode}/{cap}"
        stats[label] = await workload(mode, 10000, cap=cap)
        print(label, stats[label][10000], file=sys.stderr, flush=True)
        if mode == "mixed":
            gc.collect()
            tracemalloc.start()
            sample = await workload(mode, 500, cap=cap, memory=True)
            gc.collect()
            sample["after_gc"] = tracemalloc.get_traced_memory()[0]
            tracemalloc.stop()
            stats[label]["memory500"] = sample
    stats["other_tasks"] = len(asyncio.all_tasks()) - 1
    assert not stats["other_tasks"]
    return stats


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run(Path(sys.argv[1]))), indent=2))

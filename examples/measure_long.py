"""Run with -I and the path to an extracted YawnAgent source tree."""

from __future__ import annotations

import asyncio
import gc
import json
import sys
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter_ns as clock


@dataclass
class Choice:
    value: int


def metrics(samples):
    n = len(samples)
    seq = sorted(samples)
    return dict(
        n=n,
        ms=round(sum(seq) / 1e6, 4),
        mean_us=round(sum(seq) / n / 1e3, 3),
        **{f"p{p}_us": seq[(p * n - 1) // 100] / 1000 for p in (50, 95, 99)},
    )


async def measure(root):
    sys.path.insert(0, str(root.resolve() / "src"))
    import yawn_agent as ya

    assert Path(ya.__file__).resolve().is_relative_to(root.resolve() / "src")
    stats = {}

    class Local:
        chars = calls = 0

        async def complete(self, request):
            self.calls += 1
            # 12-char prompts alternate with two-char replies. Count in constant time.
            rows = request.messages
            assert rows[-1].text == f"request {self.calls - 1:04d}"
            assert (
                len(rows) % 2
                and rows[0].text == f"request {self.calls - 1 - len(rows) // 2:04d}"
            )
            self.chars += len(rows) // 2 * 14 + 12
            return ya.Reply("ok", tokens=3, input_tokens=2, output_tokens=1, attempts=1)

    for limit, window in (
        (None, None),
        (32768, None),
        (1400, None),
        (None, 1400),
        (1400, 700),
    ):
        key = f"{limit}/{window}"
        m = Local()
        agent = ya.Agent(m, window=ya.ContextWindow(window) if window else None)
        s = agent.session(history_chars=limit)
        timings = []
        for i in range(10000):
            t = clock()
            r = await s.run(f"request {i:04d}")
            timings.append(clock() - t)
            assert r.text == "ok" and r.rounds == r.attempts == 1 and r.tokens == 3
            if m.calls in (100, 1000, 1600, 10000):
                n = m.calls
                kept = min(n, limit // 14) if limit else n
                assert len(s.messages) == 2 * kept
                assert all(
                    (q.text, a.text) == (f"request {j:04d}", "ok")
                    for j, (q, a) in enumerate(
                        zip(s.messages[::2], s.messages[1::2]), n - kept
                    )
                )
                stats[f"{key}/{n}"] = {
                    **metrics(timings),
                    "rows": len(s.messages),
                    "chars": m.chars,
                    "reported_tokens": n * 3,
                }
    for limit in (None, 32768, 1400):
        gc.collect()
        tracemalloc.start()
        s = ya.Agent(Local()).session(history_chars=limit)
        for i in range(1000):
            await s.run(f"request {i:04d}")
        held, peak = tracemalloc.get_traced_memory()
        del s
        gc.collect()
        freed = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        stats[f"memory1000/{limit}"] = {"held": held, "peak": peak, "after_gc": freed}

    class Peer:
        calls = chars = 0

        async def complete(self, request):
            self.calls += 1
            self.chars += sum(len(m.text) for m in request.messages)
            await asyncio.sleep(0)
            return ya.Reply("ok", tokens=1)

    peer = Peer()
    peers = {k: ya.Agent(peer).session(scope=k, history_chars=700) for k in "ABCDE"}
    team = ya.SessionGroup(peers)
    samples = []
    for i in range(100):
        start = clock()
        await team.tell(f"public {i}")
        results = await team.collect({k: "vote" for k in peers})
        samples.append(clock() - start)
        assert all(r.text == "ok" for r in results.values())
    stats["tell5"] = {**metrics(samples), "chars": peer.chars, "calls": peer.calls}

    class Test:
        mode = ""
        calls = chars = active = peak = 0

        async def complete(self, request):
            self.calls += 1
            self.chars += sum(len(m.text) for m in request.messages)
            if self.mode == "repair":
                return ya.Reply('{"value":7}' if self.calls % 2 == 0 else '{"value":1}')
            if self.mode == "cancel":
                await request.on_text("start")
                await asyncio.Event().wait()
            if request.messages[-1].role == "user":
                return ya.Reply(
                    tool_calls=tuple(
                        ya.ToolCall(str(i), "read", "{}") for i in range(8)
                    )
                )
            assert [m.text for m in request.messages[-8:]] == ["data"] * 8
            return ya.Reply("ok")

    model = Test()

    async def read():
        model.active += 1
        model.peak = max(model.peak, model.active)
        await asyncio.sleep(0)
        model.active -= 1
        return "data"

    worker = ya.Agent(model, [ya.tool(read, parallel_safe=True)])
    validator = ya.Agent(
        model, output=ya.Structured(Choice, validate=lambda x: x.value == 7)
    )
    for mode in ("repair", "parallel", "cancel"):
        model.mode = mode
        model.calls = model.chars = 0
        samples = []
        for _ in range(100):
            start = clock()
            if mode == "repair":
                assert (await validator.session().run("go")).require() == Choice(7)
            elif mode == "parallel":
                assert (await worker.session().run("go")).calls == 8 and model.peak == 4
            else:
                async with worker.session().turn().stream("go") as stream:
                    async for event in stream:
                        if event.kind == "text":
                            break
            samples.append(clock() - start)
        stats[mode] = {**metrics(samples), "chars": model.chars, "calls": model.calls}
    stats["remaining_tasks"] = len(asyncio.all_tasks()) - 1
    assert not stats["remaining_tasks"]
    return stats


if __name__ == "__main__":
    print(json.dumps(asyncio.run(measure(Path(sys.argv[1]))), indent=2))

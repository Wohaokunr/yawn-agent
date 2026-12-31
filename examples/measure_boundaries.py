"""Offline lifecycle probes. Run with python -I examples/measure_boundaries.py SOURCE."""

import asyncio
import gc
import json
import sys
import tracemalloc
from dataclasses import make_dataclass
from pathlib import Path
from time import perf_counter_ns as clock


async def sample(root: Path) -> dict:
    sys.path[:0] = [str(root / "src"), str(root)]
    import yawn_agent as ya
    from examples.measure_long import metrics

    assert Path(ya.__file__).resolve().is_relative_to(root / "src")
    stats = {}

    class Model:
        calls = chars = 0

        async def complete(self, request):
            self.calls += 1
            rows = request.messages
            self.chars += sum(len(m.text) for m in rows)
            if rows[-1].text == "save" or (rows[0].text == "fail" and request.tools):
                return ya.Reply(
                    tool_calls=(ya.ToolCall(str(len(rows)), "save", "{}"),), tokens=1
                )
            await asyncio.sleep(0)
            return ya.Reply("ok", tokens=1)

    class Sink:
        effects = events = 0

        async def save(self, ctx: ya.ToolContext):
            if mode in {"denied", "failed"}:
                return ya.ToolOutput(
                    "no", status="denied" if mode == "denied" else "failed"
                )
            if mode == "progress":
                for i in range(1000):
                    await ctx.progress(i, 1000, "test")
            self.effects += 1
            if mode == "reconcile":
                return ya.ToolOutput("lost", status="interrupted")
            return "ok"

        def event(self, event):
            self.events += event.kind == "progress"

    model, sink = Model(), Sink()
    count = 200
    for mode in (
        "write",
        "persist",
        "denied",
        "failed",
        "progress",
        "reconcile",
        "pause",
    ):
        agent = ya.Agent(
            model, [ya.tool(sink.save, writes=mode not in {"denied", "failed"})]
        )
        calls, chars, effects = model.calls, model.chars, sink.effects
        times, commits = [], []
        dispatches = 0
        for _ in range(count):
            start = clock()
            session = agent.session(
                persist=commits.append if mode == "persist" else None,
                on_event=sink.event if mode == "progress" else None,
            )
            if mode == "pause":
                for i in range(3):
                    run = session.turn()

                    def pause(event, run=run):
                        if event.kind in {"start", "resumed"}:
                            run.steer(kind="pause")

                    run.on_event = pause
                    result = await run.resume() if i else await run.run("go")
                    assert result.reason == "paused" and not session.messages
                result = await session.resume()
            else:
                result = await session.run(
                    "fail" if mode in {"denied", "failed"} else "save"
                )
                if mode == "reconcile":
                    assert session.uncertain and result.reason == "unknown"
                    session.reconcile(session.uncertain.id, outcome="success")
                    result = await session.resume()
            times.append(clock() - start)
            assert (
                result.text == "ok"
                and result.committed
                and result.tokens == result.rounds
            ), (mode, result)
            dispatches += result.dispatched
        stats[mode] = {
            **metrics(times),
            "dispatches": dispatches,
            "writes": sink.effects - effects,
            "requests": model.calls - calls,
            "chars": model.chars - chars,
            "snapshots": len(commits),
        }
    assert sink.events == 32 * count
    stats["progress"]["observed"] = sink.events

    times = []
    for i in range(200):
        item = make_dataclass(f"Choice{i}", [("target", int)])
        start = clock()
        value = ya.Structured(item).parse('{"target":7}')
        times.append(clock() - start)
        assert value.target == 7
    stats["distinct_contracts"] = metrics(times)
    tool = ya.tool(sink.save)
    times = []
    for i in range(5000):
        start = clock()
        valid = tool.accepts({} if i % 2 else {"ctx": 1})
        times.append(clock() - start)
        assert valid == bool(i % 2)
    stats["validation"] = metrics(times)

    summaries = 0

    def summarize(rows):
        nonlocal summaries
        assert not any(row.media or row.continuation for row in rows)
        summaries += 1
        return "archive"

    window = ya.ContextWindow(100, summarize=summarize)
    history = tuple(
        ya.Message("user" if i % 2 == 0 else "assistant", "x" * 20) for i in range(1000)
    )
    times = []
    for _ in range(100):
        start = clock()
        view = window.fit(history, protected_from=998)
        times.append(clock() - start)
        assert view[0].text == "[history] archive" and view[1:] == history[-4:]
    assert summaries == len(times)
    stats["summary"] = metrics(times)

    agent = ya.Agent(model)
    team = ya.SessionGroup({str(i): agent.session(scope=str(i)) for i in range(16)})
    for _ in range(25):
        await team.collect({k: "vote" for k in team})
    for only in (None, ["0"]):
        times = []
        data = ""
        for _ in range(100):
            start = clock()
            data = json.dumps(team.snapshot(only=only))
            times.append(clock() - start)
        stats["one" if only else "all"] = {**metrics(times), "bytes": len(data)}

    def runs():
        return sum(isinstance(x, ya.AgentRun) for x in gc.get_objects())

    pool = ya.WorkerPool(lambda: (4, 1))

    def make_team():
        return ya.SessionGroup(
            {i: agent.session(scope=str(i)) for i in range(1024)}, pool=pool
        )

    group = make_team()
    start = clock()
    answers = await group.collect({k: "q" for k in group})
    elapsed = (clock() - start) / 1e6
    assert len(answers) == 1024 and all(r.text == "ok" for r in answers.values())
    del group, answers
    gc.collect()
    before = runs()
    tracemalloc.start()
    team = make_team()
    task = asyncio.create_task(team.collect({k: "q" for k in team}))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    active, tasks = runs() - before, len(asyncio.all_tasks())
    answers = await task
    assert all(r.text == "ok" and r.tokens == 1 for r in answers.values())
    del answers, task
    await asyncio.sleep(0)
    held, peak = tracemalloc.get_traced_memory()
    del team
    gc.collect()
    after = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    assert not pool._active and not pool._waiting
    assert runs() == before and len(asyncio.all_tasks()) == 1
    stats["pool"] = {
        "ms": elapsed,
        "held": held,
        "peak": peak,
        "after_gc": after,
        "active": active,
        "tasks": tasks,
        "extra_tasks": 0,
        "remaining_runs": 0,
    }
    return stats


if __name__ == "__main__":
    print(json.dumps(asyncio.run(sample(Path(sys.argv[1]).resolve())), indent=2))

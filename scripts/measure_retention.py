"""Exercise the installed wheel beyond 10k turns and supersede in-flight replies."""

import asyncio
import json
import sys
from importlib.metadata import version
from time import perf_counter_ns

from yawn_agent import Agent, ContextWindow, Reply


async def sample():
    class Offline:
        count = chars = 0

        async def complete(self, request):
            self.count += 1
            self.chars += sum(len(m.text) for m in request.messages)
            if request.messages[-1].text == "change":
                receipts.append(run.steer("updated", kind="correct"))
                return Reply("superseded", tokens=3, attempts=1)
            return Reply("ok", tokens=3, attempts=1)

    model = Offline()
    agent = Agent(model, window=ContextWindow(chars=700))
    session = agent.session(history_chars=1400)
    started = perf_counter_ns()
    batches = []
    for i in range(25000):
        result = await session.run(f"turn {i:05d}")
        assert result.text == "ok" and result.committed and result.tokens == 3
        if (i + 1) % 1000 == 0:
            batches.append(perf_counter_ns() - started)
            started = perf_counter_ns()
    assert model.count == 25000 and len(session.messages) == 232
    chars = model.chars
    receipts = []
    started = perf_counter_ns()
    for _ in range(200):
        run = agent.session().turn()
        final = await run.run("change")
        assert (final.text, final.rounds, final.tokens) == ("ok", 2, 6)
        assert [m.text for m in run.session.messages] == ["change", "updated", "ok"]
    corrected = perf_counter_ns() - started
    assert len(receipts) == 200 and all(r.status == "processed" for r in receipts)
    return {
        "python": sys.version,
        "version": version("yawn-agent"),
        "thousands_ns": batches,
        "rows": len(session.messages),
        "chars": chars,
        "model_calls": model.count,
        "tokens": 3 * model.count,
        "corrections_ns": corrected,
        "corrected_chars": model.chars - chars,
        "extra_tasks": len(asyncio.all_tasks()) - 1,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(sample())))

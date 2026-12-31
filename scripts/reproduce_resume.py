import asyncio
import json

from yawn_agent import (
    Agent,
    Budget,
    Reply,
    ToolCall,
    ToolLimits,
    ToolOutput,
    Wait,
    tool,
)


class Offline:
    def __init__(self, width=None):
        self.requests = []
        self.width = width

    async def complete(self, request):
        self.requests.append([m.text for m in request.messages])
        i = len(self.requests)
        if self.width and request.tools:
            return Reply(
                tool_calls=tuple(ToolCall(f"{i}-{j}", "read", "{}") for j in range(2))
            )
        if not self.width and i == 1:
            return Reply(
                tool_calls=(ToolCall("1", "write", "{}"),), tokens=2, attempts=1
            )
        return Reply("done", tokens=3, attempts=1)


async def experiment(mode):
    model = Offline()
    armed = False

    def write():
        raise AssertionError

    def event(e):
        nonlocal armed
        if e.kind == "resumed":
            armed = True
            if mode == "pause":
                run.steer(kind="pause", scope="x")

    async def current():
        if armed and mode == "timeout":
            raise asyncio.TimeoutError
        return True

    session = Agent(model, [tool(write, writes=True)]).session(
        scope="x",
        review=lambda _: Wait("external", "result", "1"),
        on_event=event,
        current=current,
    )
    a = await session.run("save")
    original = session.checkpoint
    run = session.turn()
    try:
        await run.resume({a.waiting[0].id: "saved"})
    except asyncio.TimeoutError:
        pass
    cp = session.checkpoint
    result = run.result
    assert original and result
    stats = {
        "first": a.reason,
        "original": len(original.operations),
        "reason": result.reason,
        "checkpoint": [len(cp.operations), len(cp.waiting), len(cp.writes)]
        if cp
        else None,
        "writes": len(result.writes),
    }
    if cp:
        mode = "finish"
        final = await session.resume()
        stats.update(final=final.reason, final_writes=len(final.writes))
    stats["requests"] = model.requests
    return stats


async def parallel(width):
    m = Offline(width)

    async def read():
        return ToolOutput("failed", status="failed")

    r = (
        await Agent(
            m,
            [tool(read, parallel_safe=True)],
            Budget(batch=ToolLimits(parallel=width)),
        )
        .session()
        .run("test")
    )
    return {
        "rounds": r.rounds,
        "calls": r.calls,
        "dispatched": r.dispatched,
        "requests": m.requests,
    }


async def main():
    print(
        json.dumps(
            {
                **{m: await experiment(m) for m in ("pause", "timeout", "ok")},
                **{str(i): await parallel(i) for i in (1, 2)},
            },
            indent=2,
        )
    )


asyncio.run(main())

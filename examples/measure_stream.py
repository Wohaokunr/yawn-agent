"""Offline flood with a stalled subscriber, then full ordered drain."""

import asyncio

from yawn_agent import Agent, ModelRequest, Reply


async def measure() -> None:
    sending = asyncio.Event()
    count = 10_000

    class Flood:
        async def complete(self, request: ModelRequest) -> Reply:
            assert request.on_text is not None
            sending.set()
            for index in range(count):
                await request.on_text(str(index))
            return Reply("done", tokens=3)

    run = Agent(Flood()).session().turn()
    async with run.stream("start") as events:
        await sending.wait()
        # Inspect the implementation only for this measurement.
        assert run._stream is not None
        peak = run._stream.qsize()
        seen = 0
        last = None
        async for event in events:
            last = event
            peak = max(peak, run._stream.qsize())
            if event.kind == "text":
                assert event.text == str(seen)
                seen += 1
        assert last and last.kind == "end" and last.status == "stop"
    assert seen == count and run.result and run.result.text == "done"
    print(f"deltas={seen} queued_peak={peak} audit={len(run.events)}")


if __name__ == "__main__":
    asyncio.run(measure())

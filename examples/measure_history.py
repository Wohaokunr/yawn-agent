"""Compare retained history and traced Python allocations. No model or file access."""

import asyncio
import gc
import tracemalloc

from yawn_agent import Agent, ContextWindow, Media, Message, ModelRequest, Reply


class Offline:
    async def complete(self, request: ModelRequest) -> Reply:
        return Reply("ok")


async def measure(history_chars: int | None) -> dict[str, int]:
    gc.collect()
    tracemalloc.start()
    try:
        agent = Agent(Offline(), window=ContextWindow(8192))
        session = agent.session(history_chars=history_chars)
        for i in range(200):
            image = Media("image", str(i) + "x" * 4096)
            result = await session.run(Message("user", str(i), (image,)))
            assert result.text == "ok"
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    media = sum(len(a.source) for m in session.messages for a in m.media)
    return {"rows": len(session.messages), "media_chars": media, "peak_bytes": peak}


async def main() -> None:
    for limit in (None, 32768):
        stats = await measure(limit)
        print(
            f"history_chars={limit} rows={stats['rows']} "
            f"media_chars={stats['media_chars']} peak_bytes={stats['peak_bytes']}"
        )


if __name__ == "__main__":
    asyncio.run(main())

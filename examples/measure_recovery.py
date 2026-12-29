"""Offline comparison. Run the same file under the baseline and candidate interpreters."""

from __future__ import annotations

import asyncio
import gc
import json
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

from yawn_agent import Agent, Checkpoint, ContextWindow, Reply, ToolCall, Wait, tool

SCOPE = "synthetic-v1"


async def measure(root: Path, size: int, bounded: bool, resume: bool) -> dict:
    store = None
    if bounded:
        from yawn_agent import Results

        store = Results(
            root / "external",
            owner=SCOPE,
            version="v1",
            expires=time.time() + 3600,
            allowed=lambda: root.is_dir(),
            threshold=128,
        )
    scope = store.scope if store else SCOPE
    requests = []

    class Offline:
        async def complete(self, request):
            last = request.messages[-1]
            requests.append(sum(len(m.text.encode()) for m in request.messages))
            if last.text.startswith("turn"):
                return Reply("ok", tokens=1)
            if last.role == "user":
                return Reply(tool_calls=(ToolCall("a", "read", "{}"),), tokens=1)
            if last.call_id == "a":
                assert len(last.text) <= 128
                return Reply(tool_calls=(ToolCall("b", "save", "{}"),), tokens=1)
            assert last.call_id == "b" and "declined" in last.text
            return Reply("kept", tokens=1)

    def read():
        assert not resume
        return "x" * size

    def save():
        raise AssertionError("Unauthorized write")

    agent = Agent(
        Offline(),
        [tool(read, version="1"), tool(save, version="1", writes=True)],
        window=ContextWindow(chars=4096, tool_chars=128),
        project=store.project if store else None,
    )
    checkpoint = root / "state"
    state = None
    if resume:
        # Private, one-consumer temporary fixture. The file is taken once.
        checkpoint = checkpoint.rename(root / "claimed")
        state = Checkpoint.load(
            checkpoint.read_text(encoding="utf-8"),
            lambda actor, key: actor == scope and bool(key),
        )
        saved = next(
            m.text for m in state.history if m.role == "tool" and m.call_id == "a"
        )
        if store:
            ref = json.loads(saved)["ref"]
            assert (root / "external" / ref).stat().st_size == size
        else:
            assert len(saved) == size and not saved.strip("x")
    session = agent.session(
        scope=scope,
        checkpoint=state,
        history_chars=4096,
        current=store.current if store else None,
        review=lambda i: (
            Wait("confirm", "save?", SCOPE) if i.call.name == "save" else None
        ),
    )
    if state:
        result = await session.resume({state.waiting[0].id: False})
        assert result.text == "kept" and result.rounds == 3 and not result.writes
        return {
            "reads": store.reads if store else 0,
            "history_text": sum(len(m.text.encode()) for m in session.messages),
            "verified": True,
        }
    for i in range(200):
        assert (await session.run(f"turn {i}")).text == "ok"
    requests.clear()
    gc.collect()
    tracemalloc.start()
    result = await session.run("read then save")
    assert result.reason == "waiting"
    state = session.checkpoint
    assert state
    data = state.dumps(
        lambda s: s.scope == scope and len(s.waiting) == 1 and not s.writes
    )
    checkpoint.write_text(data, encoding="utf-8")
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return {
        "input": size,
        "bounded": bounded,
        "request_text": requests,
        "snapshot": checkpoint.stat().st_size,
        "external": sum(p.stat().st_size for p in (root / "external").iterdir())
        if store
        else 0,
        "peak": peak,
    }


def compare():
    for size in (1024, 1024**2, 8 * 1024**2, 20 * 1024**2):
        for bounded in (False, True):
            if bounded and "--baseline" in sys.argv:
                continue
            with tempfile.TemporaryDirectory() as name:
                stats = asyncio.run(measure(Path(name), size, bounded, False))
                flags = ["-I"] if sys.flags.isolated else []
                reply = subprocess.check_output(
                    [
                        sys.executable,
                        *flags,
                        __file__,
                        "--resume",
                        name,
                        str(size),
                        str(int(bounded)),
                    ]
                )
                print(json.dumps({**stats, **json.loads(reply)}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--resume"]:
        print(
            json.dumps(
                asyncio.run(
                    measure(
                        Path(sys.argv[2]),
                        int(sys.argv[3]),
                        bool(int(sys.argv[4])),
                        True,
                    )
                )
            )
        )
    else:
        compare()

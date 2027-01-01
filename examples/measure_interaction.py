"""Compare trusted YawnAgent source trees offline with one isolated interpreter."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import subprocess
import sys
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter


@dataclass(frozen=True)
class Choice:
    target: int
    speech: str = ""


def ms(start: float) -> float:
    return (perf_counter() - start) * 1000


async def sample(root: Path) -> dict:
    sys.path[:0] = [str(root / "src"), str(root)]
    import yawn_agent as ya
    from examples import measure_stream, werewolf

    assert Path(ya.__file__).resolve().is_relative_to(root / "src")
    assert Path(werewolf.__file__).resolve().is_relative_to(root / "examples")
    stats = {}

    class Offline:
        async def complete(self, request):
            if request.messages[-1].text == "ask":
                return ya.Reply(tool_calls=(ya.ToolCall("1", "save", "{}"),), tokens=1)
            return ya.Reply("ok", tokens=1)

    agent = ya.Agent(Offline())
    for observe in (False, True):
        count = 0

        def event(_):
            nonlocal count
            count += 1

        start = perf_counter()
        for _ in range(500):
            result = await agent.session(on_event=event if observe else None).run("hi")
            assert result.text == "ok"
        stats["observed500_ms" if observe else "chat500_ms"] = ms(start)
        assert bool(count) == observe
    stats["events"] = count

    async def dialogue(turns):
        session = agent.session()
        for index in range(turns):
            result = await session.run(f"request {index:04d}")
            assert result.text == "ok"
        assert len(session.messages) == 2 * turns
        return session

    start = perf_counter()
    history = await dialogue(1600)
    stats["long1600_ms"] = ms(start)
    rows = tuple(history.messages) + (ya.Message("user", "another"),)
    window = ya.ContextWindow(4096)
    times = []
    for _ in range(40):
        start = perf_counter()
        visible = window.fit(rows, protected_from=len(rows) - 1)
        times.append(ms(start))
        assert visible == rows[-585:]
    stats["fit40_ms"] = sum(times)
    stats["fit_p95_ms"] = sorted(times)[37]

    start = perf_counter()
    contract = ya.Structured(Choice)
    for _ in range(499):
        ya.Structured(Choice)
    stats["schema500_ms"] = ms(start)
    start = perf_counter()
    for _ in range(5000):
        assert contract.parse('{"target":3}') == Choice(3)
    stats["parse5000_ms"] = ms(start)

    start = perf_counter()
    stats.update(await measure_stream.measure())
    stats["stream10000_ms"] = ms(start)

    class Peer:
        async def complete(self, request):
            await asyncio.sleep(0)
            return ya.Reply("ok", tokens=1)

    pool = ya.WorkerPool(lambda: (4, 1))
    limits = ya.Budget(rounds=280)
    prompts = {str(i): "choose" for i in range(7)}
    peer = ya.Agent(Peer())

    async def wave(group):
        account = ya.SharedBudget(limits)
        peers = {k: peer.session(scope=k, shared=account) for k in prompts}
        team = ya.SessionGroup(peers, pool=pool) if group else None

        async def decide(name):
            async with pool.slot(name):
                return await peers[name].run(prompts[name])

        start = perf_counter()
        for _ in range(40):
            if team:
                results = (await team.collect(prompts)).values()
            else:
                results = await asyncio.gather(*(decide(k) for k in peers))
            assert all(r.text == "ok" for r in results)
        stats["team7x40_ms" if group else "peers7x40_ms"] = ms(start)
        assert account.rounds == account.tokens == 280
        return account, peers

    await wave(False)
    if hasattr(ya, "SessionGroup"):
        account, peers = await wave(True)
        start = perf_counter()
        data = json.dumps(
            [account.snapshot(), {k: s.snapshot() for k, s in peers.items()}]
        )
        stats["group_dump_ms"] = ms(start)
        stats["group_bytes"] = len(data.encode())
        start = perf_counter()
        usage, saved = json.loads(data)
        restored = ya.SharedBudget.restore(usage, limit=limits)
        fresh = {
            k: peer.session(scope=k, shared=restored, snapshot=s)
            for k, s in saved.items()
        }
        stats["group_restore_ms"] = ms(start)
        assert all(fresh[k].messages == s.messages for k, s in peers.items())
        assert (await fresh["0"].run("one more")).reason == "budget"

    @ya.tool(version="1")
    def save() -> str:
        raise AssertionError("Denied writes must never run")

    def review(_):
        return ya.Wait("confirm", "confirm?", "v1")

    reviewer = ya.Agent(Offline(), (save,))
    pending = reviewer.session(scope="demo", review=review)
    pending.messages.extend(rows[:400])
    waiting = await pending.run("ask")
    assert waiting.reason == "waiting" and pending.checkpoint is not None
    start = perf_counter()
    data = pending.checkpoint.dumps(lambda state: state.scope == "demo")
    stats["dump_ms"] = ms(start)
    stats["checkpoint_bytes"] = len(data.encode())
    start = perf_counter()
    state = ya.Checkpoint.load(data, lambda scope, key: scope == "demo" and bool(key))
    fresh = reviewer.session(scope="demo", checkpoint=state, review=review)
    answer = await fresh.resume({state.waiting[0].id: False})
    stats["resume_ms"] = ms(start)
    assert answer.text == "ok" and answer.rounds == 2

    # Use the same test workload on both archived and new source trees.
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    from tests.scenarios.werewolf import Offline as PlayerStrategy

    class Player(PlayerStrategy):
        calls = chars = active = peak = 0
        fixed = delayed = False

        async def complete(self, request):
            self.calls += 1
            self.chars += sum(len(m.text) for m in request.messages)
            if not self.fixed:
                return await super().complete(request)
            view = json.loads(request.messages[-1].text)
            if self.delayed and view["阶段"] == "投票":
                self.active += 1
                self.peak = max(self.active, self.peak)
                await asyncio.sleep(0.02)
                self.active -= 1
            text = "请说明理由" if view["阶段"] == "发言" else ""
            return ya.Reply(json.dumps({"target": view["候选"][0], "speech": text}))

    for label, seed in (
        ("game1", 1),
        ("game7", 7),
        ("game8", 8),
        ("fixed", 7),
        ("delay", 7),
    ):
        start = perf_counter()
        player = Player(seed)
        player.fixed = label in ("fixed", "delay")
        player.delayed = label == "delay"
        game = werewolf.Village(player, seed, lambda _: None)
        if player.delayed:
            await game.council()
            stats["peak_votes"] = player.peak
        else:
            winner = await game.play()
            assert winner
        elapsed = ms(start)
        assert player.calls == game.budget.rounds
        stats[f"{label}_ms"] = elapsed
        stats[f"{label}_calls"] = player.calls
        stats[f"{label}_chars"] = player.chars
        stats[f"{label}_us_per_call"] = elapsed * 1000 / player.calls
        if label == "fixed":
            stats["transcript"] = game.public

    if hasattr(werewolf, "Save"):
        writes = []

        class TimedSave(werewolf.Save):
            def write(self, account, state=None):
                start = perf_counter()
                super().write(account, state)
                writes.append(ms(start))

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "game.db"
            start = perf_counter()
            game = werewolf.Village(Player(7), 7, lambda _: None, save=TimedSave(path))
            paused = await game.play(1)
            assert paused == "暂停"
            split = perf_counter()
            game = werewolf.Village(
                Player(7),
                7,
                lambda _: None,
                save=TimedSave(path, resume=True),
                resume=True,
            )
            stats["takeover_ms"] = ms(split)
            await game.play()
            stats["saved_game7_ms"] = ms(start)
            stats["saved_bytes"] = path.stat().st_size
            stats["writes"] = len(writes)
            stats["max_write_ms"] = max(writes)
            assert game.budget.rounds == stats["game7_calls"]
    lines = Path(werewolf.__file__).read_text(encoding="utf-8").splitlines()
    stats["game_lines"] = len(lines)
    stats["game_code"] = sum(
        bool(s.strip()) and not s.lstrip().startswith("#") for s in lines
    )

    # Measure the longest gap seen by a second coroutine during real log I/O.
    from tests.scenarios.investigate import investigate

    with TemporaryDirectory() as folder:
        task = asyncio.create_task(investigate(Path(folder)))
        start = last = perf_counter()
        longest = 0.0
        while not task.done():
            await asyncio.sleep(0.001)
            now = perf_counter()
            longest = max(longest, now - last)
            last = now
        stats["log_ms"] = ms(start)
        stats["log_gap_ms"] = longest * 1000
        assert (await task)["evidence"] == [1, 512, 2000, 81001]

    # Keep allocation tracing out of all wall time samples.
    gc.collect()
    tracemalloc.start()
    for _ in range(40):
        visible = window.fit(rows, protected_from=len(rows) - 1)
    stats["fit_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    gc.collect()
    tracemalloc.start()
    session = await dialogue(1600)
    stats["held_bytes"], stats["peak_bytes"] = tracemalloc.get_traced_memory()
    del session
    gc.collect()
    stats["after_gc_bytes"] = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    assert len(asyncio.all_tasks()) == 1
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--raw", type=Path, help="Keep numeric samples in root order")
    parser.add_argument("--single", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.single:
        print(json.dumps(asyncio.run(sample(args.roots[0].resolve()))))
    else:
        runs = {root: [] for root in args.roots}
        if args.samples < 1 or len(runs) != len(args.roots):
            parser.error("Choose distinct source trees and a positive sample count")
        expected = None
        for index in range(1 + args.samples):
            for root in args.roots[:: -1 if index % 2 else 1]:
                cmd = [sys.executable, "-I", __file__, "--single", str(root)]
                row = json.loads(subprocess.check_output(cmd))
                transcript = row.pop("transcript")
                if expected is None:
                    expected = transcript
                assert transcript == expected
                if index:
                    runs[root].append(
                        {key: round(value, 4) for key, value in row.items()}
                    )
        if args.raw:
            args.raw.write_text(
                json.dumps(list(runs.values()), indent=2), encoding="utf-8"
            )
        for root, rows in runs.items():
            metrics = {
                key: round(median(row[key] for row in rows), 3) for key in rows[0]
            }
            print(
                json.dumps(
                    {"root": str(root.resolve()), "python": sys.version, **metrics}
                )
            )

"""Compare a pair of clean source roots using the same isolated Python and SDK."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics
import subprocess
import sys
import tracemalloc
from contextlib import AsyncExitStack
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from time import perf_counter_ns as now
from timeit import timeit
from types import SimpleNamespace
from unittest.mock import patch


def root(path: Path) -> None:
    agent, inference = path / "yawn-agent", path / "yawn-inference"
    sys.path[:0] = [str(agent / "src"), str(inference / "src")]
    legacy = agent / "integrations/yawn-agent-inference/src"
    if (legacy / "yawn_agent_inference/__init__.py").is_file():
        sys.path.insert(0, str(legacy))


class World:
    def initial(self, names):
        return {"step": 0}

    def observe(self, state, name):
        return {"actions": {}, "nearby": [], "step": state["step"]}

    def advance(self, state, step, actions):
        state["step"] = step
        return {}


async def sample(path: Path) -> dict:
    root(path)
    import yawn_inference as i

    import yawn_agent as a

    for module, name in ((a, "yawn-agent"), (i, "yawn-inference")):
        assert Path(module.__file__).is_relative_to(path / name / "src")
    cold = await asyncio.to_thread(
        subprocess.check_output,
        [
            sys.executable,
            "-I",
            "-c",
            """import sys, time
sys.path.insert(0, sys.argv[1])
start = time.perf_counter_ns()
import yawn_agent
print((time.perf_counter_ns() - start) / 1e6)
assert yawn_agent.__file__.startswith(sys.argv[1])
assert "yawn_inference" not in sys.modules
""",
            str(path / "yawn-agent" / "src"),
        ],
    )
    data = {"import_ms": float(cold)}
    payloads = sha256()
    modern = hasattr(i, "complete")
    bridge = import_module(
        "yawn_agent.integrations.inference" if modern else "yawn_agent_inference"
    )

    def time_us(name, op, count=1000):
        data[name + "_us"] = timeit(op, number=count) * 1e6 / count

    class Echo:
        async def complete(self, request):
            return a.Reply("ok", tokens=1, attempts=1)

    model = Echo()
    agent = a.Agent(model)
    time_us("agent", lambda: a.Agent(model), 5000)
    time_us("session", agent.session, 5000)

    @a.tool
    def number(value: int) -> int:
        """Look up a number."""
        return value

    class Read:
        async def complete(self, request):
            n = sum(m.role == "tool" for m in request.messages)
            if n == 2:
                return a.Reply("ok", tokens=1, attempts=1)
            call = a.ToolCall(str(n), "number", '{"value":7}')
            return a.Reply(tool_calls=(call,), tokens=1, attempts=1)

    for name, definition, rounds in (
        ("one", agent, 1),
        ("tools", a.Agent(Read(), [number]), 3),
    ):
        await definition.run("go")
        start = now()
        for _ in range(500):
            result = await definition.run("go")
            assert result.text == "ok" and result.rounds == rounds == result.attempts
            assert result.dispatched == rounds - 1
        data[name + "_us"] = (now() - start) / 500_000

    messages = (a.Message("user", "x" * 72), a.Message("assistant", "y" * 72)) * 4
    step = a.AgentRound(0, False, False)
    for n in (0, 2, 8, 64):
        tools = [
            a.Tool(
                a.ToolSpec(f"read{k}", number.spec.description, number.spec.parameters),
                number.execute,
            )
            for k in range(n)
        ]
        definition = a.Agent(model, tools=tools)
        directory = definition._directory(frozenset(), frozenset(), None)

        def build(definition=definition, directory=directory):
            return definition._request(step, messages, directory)

        request = build()

        def encode(request=request):
            return i.request_params(
                "model", bridge.translate(request), responses=True, stream=False
            )

        params = encode()

        def wire(params=params):
            return json.dumps(
                params, ensure_ascii=False, separators=(",", ":")
            ).encode()

        time_us(f"build{n}", build, 5000)
        time_us(f"params{n}", encode, 300)
        time_us(f"json{n}", wire, 300)
        data[f"payload{n}_bytes"] = len(wire())
        payloads.update(json.dumps(params, sort_keys=True).encode())
        if n == 64:
            selection = a.AgentRun(definition)._selection
            allowed = frozenset(t.spec.name for t in tools[:8])
            time_us("offer64", lambda selection=selection: selection.offer("grant"))
            time_us(
                "filter64",
                lambda definition=definition, allowed=allowed: definition._directory(
                    frozenset(), frozenset(), allowed
                ),
            )
            narrowed = definition._request(
                step, messages, definition._directory(frozenset(), frozenset(), allowed)
            )
            assert encode(narrowed) == encode(
                a.ModelRequest(messages, request.tools[:8])
            )
            data["filtered_bytes"] = len(wire(encode(narrowed)))
            payloads.update(json.dumps(encode(narrowed), sort_keys=True).encode())

    window = a.ContextWindow(chars=2048)
    for n in (0, 128, 8192):
        chat = a.Agent(model, window=window).session()
        chat._commit(list(messages) * (n // 8))
        tail = (a.Message("user", "go"),)
        time_us(
            f"window{n}",
            lambda chat=chat, tail=tail: window._select((), chat.messages, tail, None),
        )

    class Delegate:
        peak = live = 0

        async def complete(self, request):
            if request.messages[-1].text == "lead":
                tasks = [{"to": str(k), "task": "work"} for k in range(8)]
                call = a.ToolCall("id", "ask_team", json.dumps({"tasks": tasks}))
                return a.Reply(tool_calls=(call,), tokens=1, attempts=1)
            if request.messages[-1].text == "work":
                self.live += 1
                self.peak = max(self.peak, self.live)
                await asyncio.sleep(0)
                self.live -= 1
            return a.Reply("ok", tokens=1, attempts=1)

    for cap in (None, 100):
        delegate = Delegate()
        seats = [a.Agent(name=str(k)) for k in range(9)]
        team = a.Team(
            seats,
            leader=seats[-1],
            model=delegate,
            peers={"8": [str(k) for k in range(8)]},
            budget=a.Budget(rounds=16, tokens=cap),
        )
        start = now()
        for _ in range(30):
            thread = team.session()
            assert (await thread.run("lead")).text == "ok"
            assert thread.shared.rounds == 10
        name = "strict" if cap else "team"
        data[name + "_ms"] = (now() - start) / 30e6
        data[name + "_peak"] = delegate.peak
        data[name + "_rounds"] = thread.shared.rounds

    class Wait:
        async def complete(self, request):
            return a.Reply('{"action":"wait"}', tokens=1, attempts=1)

    def town():
        return a.Simulation(
            agents=[a.Agent(name=str(k)) for k in range(32)],
            world=World(),
            model=Wait(),
            talk=False,
        )

    for n in (8, 32, 96):
        sim = town()
        start = now()
        for _ in range(n):
            record = await sim.run(1)
        if modern:
            record = sim.snapshot()
        data[f"incremental{n}_ms"] = (now() - start) / 1e6
        assert len(record["frames"]) == n and record["budget"]["rounds"] == n * 32
        start = now()
        snapshot = sim.snapshot()
        data[f"snapshot{n}_ms"] = (now() - start) / 1e6
        assert snapshot["frames"] == record["frames"]

    tracemalloc.start()
    snapshot = sim.snapshot()
    data["snapshot96_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    sim = town()
    start = now()
    batch = await sim.run(96)
    if modern:
        batch = sim.snapshot()
    data["batch96_ms"] = (now() - start) / 1e6
    assert snapshot["frames"] == batch["frames"]
    data["decisions"] = batch["budget"]["rounds"]
    data["verified"] = {
        "frames": sha256(
            json.dumps(batch["frames"], sort_keys=True).encode()
        ).hexdigest(),
        "payloads": payloads.hexdigest(),
    }

    route = i.Route("local", "https://example.invalid/v1", "offline")
    for pools in (1, 4, 2, 1):
        # Load SDK modules before the timed comparison. Never send a request.
        start = now()
        for _ in range(10):
            owners = [i.ClientPool() for _ in range(pools)]
            for k in range(4):
                owners[k % pools].get(
                    "default", route.base_url, route.key, proxy=None, retry=False
                )
            for owner in owners:
                await owner.close()
        data[f"pools{pools}_ms"] = (now() - start) / 10e6

    # Count real SDK objects. Replace only the outbound provider call.
    made = closed = sent = 0
    started = asyncio.Event()

    def create(*args, **kwargs):
        nonlocal made
        sdk = i.new_client(*args, **kwargs)
        made += 1
        close = sdk.close

        async def tracked():
            nonlocal closed
            await close()
            closed += 1

        sdk.close = tracked
        return sdk

    async def provider(client, params, **kwargs):
        nonlocal sent
        sent += 1
        if sent == 4:
            started.set()
            await asyncio.Event().wait()
        calls = []
        if sent < 3:
            fn = SimpleNamespace(name="number", arguments='{"value":7}')
            calls.append(SimpleNamespace(id=str(sent), function=fn))
        choice = SimpleNamespace(
            message=SimpleNamespace(content="ok", tool_calls=calls),
            finish_reason="tool_calls" if calls else "stop",
        )
        return SimpleNamespace(choices=[choice])

    baseline = asyncio.all_tasks()
    with (
        patch("yawn_inference.clients.new_client", create),
        patch("yawn_inference.transport.request_completion", provider),
    ):
        for cancel in (False, True):
            async with AsyncExitStack() as stack:
                bound = route
                if not modern:
                    client = await stack.enter_async_context(
                        i.Client({"default": route})
                    )
                    bound = bridge.InferenceModel(client)
                work = a.Agent(bound, [number]).run("go")
                if cancel:
                    task = asyncio.create_task(work)
                    await asyncio.wait_for(started.wait(), 5)
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    assert task.cancelled()
                else:
                    answer = await work
                    assert answer.dispatched == 2 and answer.attempts == 3
                    assert answer.tokens is None  # no model or fabricated token total
            assert closed == made == 1 + int(cancel)
    data.update(
        created=made,
        closed=closed,
        attempts=sent,
        pending=len(asyncio.all_tasks() - baseline),
    )
    assert not data["pending"] and sent == 4
    return data


def compare(roots: list[Path], count: int) -> None:
    from importlib.metadata import version

    rows = [[], []]
    verified = None
    for n in range(count + 1):
        for index in (0, 1) if n % 2 == 0 else (1, 0):
            output = subprocess.check_output(
                [sys.executable, "-I", __file__, "--sample", str(roots[index])]
            )
            sample = json.loads(output)
            proof = sample.pop("verified")
            if verified is None:
                verified = proof
            assert proof == verified, "Different wire parameters or simulation frames"
            if n:
                rows[index].append(sample)
    summary = []
    for group in rows:
        summary.append(
            {key: statistics.median(row[key] for row in group) for key in group[0]}
        )
    print(
        json.dumps(
            {
                "python": sys.version,
                "platform": platform.platform(),
                "sdk": version("openai"),
                "anyio": version("anyio"),
                "httpx": version("httpx"),
                "httpx2": version("httpx2"),
                "matching_sha256": verified,
                "warmup": 1,
                "samples": count,
                "median": summary,
                "raw": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="*", type=Path)
    parser.add_argument("--sample", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    args = parser.parse_args()
    if args.sample:
        print(json.dumps(asyncio.run(sample(args.sample.resolve()))))
    elif len(args.roots) == 2 and args.samples > 0:
        compare([path.resolve() for path in args.roots], args.samples)
    else:
        parser.error(
            "Supply baseline and candidate directories, each containing both repositories"
        )

"""32 名居民的森林实验。在线运行需指定步数和每个世界的 Token 上限，回放不发请求。"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Any

from yawn_agent import Agent, Budget, Model, Simulation

if TYPE_CHECKING:
    from yawn_inference import Route

if __package__:
    from .forest import ADULT, BOX, CAPACITY, HUNGRY, TIMBER, Forest
else:
    from forest import ADULT, BOX, CAPACITY, HUNGRY, TIMBER, Forest

Row = dict[str, Any]
RULES = (
    "You choose what matters to you. Hunger rises by one per step. Eating one fruit "
    "reduces hunger by six. Pick or chop a tree by local plot number. Chopping yields "
    "one wood and stops fruit growth. Replanting costs one fruit. Build spends one "
    "wood on the river crossing. Go moves one edge per step. Give transfers one fruit. "
    "Store and take move one item between your bag and the box. No action is compulsory."
)


def town(
    model: Model | Route | None, seed: int, talk: bool, budget: Budget
) -> Simulation:
    return Simulation(
        world=Forest(seed),
        model=model,
        seed=seed,
        talk=talk,
        budget=budget,
        agents=[Agent(name=f"居民{i:02d}", instructions=RULES) for i in range(32)],
    )


def summary(trace: Row) -> Row:
    """Use settled facts. Missing usage stays unknown, never imputed as zero."""
    frames = trace["frames"]
    final = frames[-1]["state"] if frames else trace["initial"]
    decisions = [d for f in frames for d in f["decisions"].values()]
    outcomes = [(n, r) for f in frames for n, r in f["outcomes"].items()]
    actual = [(n, r["action"]) for n, r in outcomes if r["ok"]]
    eaten = Counter(n for n, action in actual if action == "eat")
    hungry = sum(
        p["hunger"] >= HUNGRY for f in frames for p in f["state"]["people"].values()
    )
    count = len(frames) * len(trace["residents"])
    failures = Counter(d["reason"] for d in decisions if d["reason"] != "stop")
    attempts = [d["attempts"] for d in decisions]
    unsettled = trace["budget"]["rounds"] - sum(d["rounds"] for d in decisions)

    def adult_trees(state: Row) -> int:
        return sum(
            tree["age"] >= ADULT
            for site in state["trees"].values()
            for tree in site.values()
        )

    return {
        "seed": trace["seed"],
        "talk": trace["talk"],
        "steps": len(frames),
        "wakes": len(decisions),
        "model_calls": trace["budget"]["rounds"],
        "unsettled_rounds": unsettled,
        "attempts": None if unsettled or None in attempts else sum(attempts),
        "reported_tokens": sum(d["reported_tokens"] for d in decisions),
        "tokens": trace["budget"]["tokens"],
        "tools": trace["budget"]["calls"],
        "dispatched": sum(d["dispatched"] for d in decisions),
        "repairs": sum(d["repairs"] for d in decisions),
        "decision_failures": dict(failures),
        "action_failures": dict(
            Counter(
                r["reason"]
                for f in frames
                for n, r in f["outcomes"].items()
                if not r["ok"]
                and f["decisions"].get(n, {}).get("reason", "stop") == "stop"
            )
        ),
        "adult_trees": adult_trees(final),
        "trees_by_step": {
            str(f["step"]): adult_trees(f["state"])
            for f in frames
            if f["step"] % 12 == 0
        },
        "hungry_steps": hungry,
        "resident_steps": count,
        "hungry_fraction": hungry / count if count else None,
        "food_given": sum(action == "give" for _, action in actual),
        "food_eaten": {n: eaten[n] for n in trace["residents"]},
        "speech": dict(
            Counter(
                kind
                for f in frames
                for _, kind in {
                    (m["from"], m["kind"])
                    for batch in f["mail"].values()
                    for m in batch
                }
            )
        ),
        "deliveries": sum(
            len(messages) for f in frames for messages in f["mail"].values()
        ),
        "actions": dict(Counter(action for _, action in actual)),
        "bridge": final["bridge"],
    }


def inspect(trace: Row, args: argparse.Namespace) -> None:
    for frame in trace["frames"]:
        if args.step and frame["step"] != args.step:
            continue
        for n, effect in frame["outcomes"].items():
            if args.resident and args.resident != n:
                continue
            if (
                args.event
                and args.event not in (effect.get("action"), effect["reason"])
                and not (args.event == "mail" and n in frame["mail"])
            ):
                continue
            row = {
                "step": frame["step"],
                "name": n,
                "outcome": effect,
                "decision": frame["decisions"].get(n),
                "observed": frame["observations"].get(n),
                "incoming": frame["mail"].get(n, []),
            }
            print(json.dumps(row, ensure_ascii=False))


async def study(
    args: argparse.Namespace, model: Model | Route | None, *, model_name: str = ""
) -> None:
    source = args.resume or args.replay
    saved = json.loads(source.read_text("utf8")) if source else None
    modes = {"silent": (False,), "talk": (True,), "both": (False, True)}
    pairs = (
        [(saved["seed"], saved["talk"])]
        if saved
        else [(seed, talk) for seed in args.seeds for talk in modes[args.mode]]
    )
    reports = []
    for seed, talk in pairs:
        budget = Budget(
            rounds=args.calls,
            tool_calls=args.tools,
            tokens=args.tokens,
            model_seconds=45,
            max_output_tokens=512,
        )
        sim = town(model, seed, talk, budget)
        settings = {
            "model": model_name,
            "prompt": "forest-1",
            "instructions": RULES,
            "budget": asdict(budget),
            "capacity": CAPACITY,
            "box": BOX,
            "timber": TIMBER,
            "adult": ADULT,
            "hungry": HUNGRY,
            "concurrency": 8,
        }
        if saved:
            if args.resume and saved["settings"] != settings:
                raise ValueError(
                    "Resume with the recorded model, rules and budget settings"
                )
            sim.replay(saved)
        if args.replay:
            assert saved is not None
            trace = sim.snapshot()
            if summary(trace) != saved["summary"]:
                raise ValueError("Replayed metrics differ")
            print(f"重放一致，{sim.step} 步，本次推理调用 0")
            if args.resident or args.event or args.step:
                inspect(trace, args)
            return
        start = perf_counter()
        await sim.run(steps=args.steps)
        trace = sim.snapshot()
        elapsed = perf_counter() - start
        report = summary(trace)
        elapsed = elapsed + (saved["elapsed"] if saved else 0)
        trace.update(settings=settings, summary=report, elapsed=elapsed)
        args.out.mkdir(parents=True, exist_ok=True)
        path = args.out / f"{seed}-{'talk' if talk else 'silent'}-{sim.step}.json"
        if source and path.resolve() == source.resolve():
            raise ValueError("Use a different output directory")
        path.write_text(
            json.dumps(trace, ensure_ascii=False, separators=(",", ":")), "utf8"
        )
        reports.append({**report, "elapsed": elapsed, "log": path.name})
        print(path, json.dumps(reports[-1], ensure_ascii=False))
    (args.out / "summary.json").write_text(
        json.dumps(reports, indent=2, ensure_ascii=False), "utf8"
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, nargs="+", default=[42])
    parser.add_argument("--steps", type=int, help="本次推进步数")
    parser.add_argument("--out", type=Path, default=Path("town-results"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay", type=Path)
    mode.add_argument("--resume", type=Path)
    parser.add_argument("--resident")
    parser.add_argument("--step", type=int)
    parser.add_argument("--event")
    parser.add_argument(
        "--mode",
        choices=("silent", "talk", "both"),
        default="silent",
        help="both 会运行两个独立世界",
    )
    parser.add_argument("--calls", type=int, default=10000)
    parser.add_argument("--tokens", type=int)
    parser.add_argument("--tools", type=int, default=1000)
    args = parser.parse_args()
    if args.replay:
        await study(args, None)
        return
    if not args.steps or args.steps < 1 or not args.tokens or args.tokens < 1:
        parser.error("在线运行需要明确指定正数 --steps 和 --tokens（每个世界的总上限）")
    from settings import route

    await study(args, route, model_name=route.model)


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import json
import unittest
from unittest.mock import patch

from examples.forest import ADULT, TIMBER, Forest
from examples.town import summary
from yawn_agent import Agent, Budget, ModelError, Reply, Simulation, ToolCall, tool


class Orchard:
    def initial(self, names):
        return {"fruit": 1, "bags": dict.fromkeys(names, 0)}

    def observe(self, state, name):
        if name == "far":
            return {"actions": {}}
        return {
            "actions": {"pick": ["tree"]},
            "fruit": state["fruit"],
            "nearby": ["B" if name == "A" else "A"],
        }

    def advance(self, state, step, actions):
        outcomes = {}
        for name in actions:
            picked = min(state["fruit"], 1)
            state["bags"][name] += picked
            state["fruit"] -= picked
            outcomes[name] = {
                "ok": bool(picked),
                "reason": "picked" if picked else "empty",
            }
        return outcomes


class Camp(Forest):
    def initial(self, names):
        state = super().initial(names)
        state["animals"] = []
        state["people"] = {
            n: {
                "place": "grove" if n == "far" else "west",
                "food": 1,
                "wood": 0,
                "hunger": 0,
            }
            for n in names
        }
        state["trees"]["west"]["0"]["fruit"] = 3
        return state


class Script:
    def __init__(self, actions):
        self.actions = actions
        self.views = []

    async def complete(self, request):
        view = json.loads(next(m.text for m in request.messages if m.role == "user"))
        self.views.append(view)
        choice = self.actions.get((view["step"], view["name"]), {"action": "wait"})
        if isinstance(choice, BaseException):
            raise choice
        if isinstance(choice, Reply):
            return choice
        return Reply(json.dumps(choice), tokens=2, attempts=1)


def camp(model, **kwargs):
    return Simulation(
        world=Camp(),
        agents=[Agent(name=n) for n in ["A", "B", "far"]],
        model=model,
        seed=42,
        **kwargs,
    )


class SimulationTests(unittest.IsolatedAsyncioTestCase):
    async def test_incremental_run_only_copies_a_full_record_on_request(self):
        scripts = {(1, "A"): {"action": "pick", "target": "tree", "steps": 2}}

        def orchard():
            return Simulation(
                world=Orchard(),
                model=Script(scripts),
                agents=[Agent(name="A")],
                seed=42,
            )

        stepped, bulk = orchard(), orchard()
        with patch.object(Simulation, "snapshot", side_effect=AssertionError):
            for _ in range(4):
                self.assertIsNone(await stepped.run(1))
            self.assertIsNone(await bulk.run(4))
        self.assertEqual(stepped.state, bulk.state)
        record = stepped.snapshot()
        self.assertEqual(len(record["frames"]), 4)
        self.assertEqual(record["frames"], bulk.snapshot()["frames"])
        fresh = orchard()
        fresh.replay(json.loads(json.dumps(record)))
        self.assertEqual(fresh.state, stepped.state)
        record["frames"][0].clear()
        stepped.state["bags"]["A"] = -1
        self.assertEqual(stepped.state["bags"]["A"], 1)
        self.assertEqual(stepped.snapshot()["frames"], bulk.snapshot()["frames"])

    async def test_failed_settlement_rolls_back_world_and_minds_not_usage(self):
        model = Script(
            {(1, "A"): {"action": "pick", "target": "tree", "remember": "uncommitted"}}
        )
        world = Orchard()
        sim = Simulation(world=world, agents=[Agent(name="A")], model=model)
        original = sim.state

        def fail(state, step, actions):
            state["bags"]["A"] = 100
            raise ValueError("settlement")

        with (
            patch.object(world, "advance", side_effect=fail),
            self.assertRaisesRegex(ValueError, "settlement"),
        ):
            await sim.run(1)
        self.assertEqual((sim.step, sim.state), (0, original))
        self.assertEqual(sim.snapshot()["frames"], [])
        self.assertEqual(sim.snapshot()["budget"]["rounds"], 1)
        await sim.run(1)
        self.assertEqual(model.views[0], model.views[1])
        self.assertEqual(sim.state["bags"]["A"], 1)

    async def test_same_view_same_winner(self):
        async def trial(slow):
            views, replies = {}, []

            class Pick:
                async def complete(self, request):
                    view = json.loads(request.messages[-1].text)
                    name = view["name"]
                    views[name] = view
                    if name == slow:
                        await asyncio.sleep(0.01)
                    replies.append(name)
                    return Reply(
                        json.dumps(
                            {"action": "wait"}
                            if name == "far"
                            else {"action": "pick", "target": "tree"}
                        ),
                        tokens=1,
                    )

            sim = Simulation(
                world=Orchard(),
                seed=42,
                model=Pick(),
                agents=[Agent(name=n) for n in ["A", "B", "far"]],
            )
            await sim.run(steps=1)
            trace = sim.snapshot()
            self.assertEqual([views[n]["seen"]["fruit"] for n in "AB"], [1, 1])
            self.assertNotIn("fruit", str(views["far"]))
            self.assertNotIn("A", str(views["far"]))
            self.assertEqual(sum(sim.state["bags"].values()), 1)
            self.assertEqual(sim.state["fruit"], 0)
            self.assertEqual(trace["budget"]["rounds"], 3)
            self.assertEqual(replies[-1], slow)
            return sim.state

        self.assertEqual(await trial("A"), await trial("B"))

    async def test_private_messages_refusal_and_replay(self):
        script = Script(
            {
                (1, "A"): {
                    "action": "wait",
                    "steps": 4,
                    "goal": "补给",
                    "plan": "等答复",
                    "remember": "亲眼见过木箱",
                    "to": "B",
                    "say": "请把果实给我",
                    "kind": "propose",
                },
                (1, "B"): {"action": "wait", "steps": 4},
                (1, "far"): {"action": "go", "target": "home", "steps": 6},
                (2, "B"): {
                    "action": "wait",
                    "to": "A",
                    "say": "同意",
                    "kind": "accept",
                },
                (3, "B"): {
                    "action": "wait",
                    "to": "A",
                    "say": "反悔",
                    "kind": "decline",
                },
            }
        )
        sim = camp(script)
        await sim.run(2)
        snapshot = json.loads(json.dumps(sim.snapshot()))
        first, second = snapshot["frames"]
        self.assertFalse(first["observations"]["B"]["heard"])
        self.assertEqual(
            second["observations"]["B"]["heard"][0]["text"], "请把果实给我"
        )
        self.assertNotIn("A", second["observations"])
        self.assertNotIn("far", second["observations"])
        self.assertEqual(sim.state["people"]["far"]["place"], "path")
        restored = camp(script)
        restored.replay(snapshot)
        self.assertEqual(len(script.views), 4)
        self.assertEqual(restored.observe("A")["heard"][0]["text"], "同意")
        self.assertEqual(restored.observe("A")["notes"], ["亲眼见过木箱"])
        self.assertEqual(restored.observe("A")["remaining"], 2)
        await restored.run(2)
        trace = restored.snapshot()
        await sim.run(2)
        original = sim.snapshot()
        self.assertEqual(trace["frames"], original["frames"])
        self.assertEqual(trace["budget"]["tokens"], original["budget"]["tokens"])
        self.assertEqual(summary(trace)["food_given"], 0)
        self.assertEqual(
            summary(trace)["speech"], {"propose": 1, "accept": 1, "decline": 1}
        )
        self.assertEqual(
            [m["text"] for m in restored.observe("A")["heard"]], ["同意", "反悔"]
        )
        self.assertNotIn("同意", str(restored.observe("far")))
        self.assertTrue(all(p["food"] == 1 for p in sim.state["people"].values()))
        snapshot["frames"][1]["state"]["bridge"] = TIMBER
        with self.assertRaisesRegex(ValueError, "step 2"):
            camp(None).replay(snapshot)

    async def test_silent_group_and_hidden_recipients(self):
        for talk, to in ((False, "A"), (True, "far")):
            sim = camp(
                Script({(1, "B"): {"action": "wait", "say": "secret", "to": to}}),
                talk=talk,
            )
            await sim.run(1)
            trace = sim.snapshot()
            self.assertFalse(trace["frames"][0]["mail"])
            self.assertFalse(trace["frames"][0]["outcomes"]["B"]["ok"])

    async def test_cut_blocks_remaining_work_then_actor_can_change_goal(self):
        script = Script(
            {
                (1, "A"): {"action": "pick", "target": "0", "steps": 4, "goal": "采集"},
                (2, "B"): {"action": "chop", "target": "0"},
                (4, "A"): {"action": "plant", "target": "0", "goal": "补种"},
            }
        )
        sim = camp(script)
        await sim.run(4)
        trace = sim.snapshot()
        third = trace["frames"][2]
        self.assertNotIn("A", third["decisions"])
        self.assertEqual(third["outcomes"]["A"]["reason"], "blocked")
        self.assertEqual(
            third["state"]["people"]["A"]["food"],
            trace["frames"][1]["state"]["people"]["A"]["food"],
        )
        observed = trace["frames"][3]["observations"]["A"]
        self.assertEqual(observed["verified"][-1]["reason"], "blocked")
        self.assertEqual(observed["goal"], "采集")
        self.assertEqual(sim.observe("A")["goal"], "补种")
        self.assertLess(sim.state["trees"]["west"]["0"]["age"], ADULT)

    async def test_time_and_bridge_contributions(self):
        model = Script(
            {
                (1, "A"): {"action": "build", "target": "bridge"},
                (2, "A"): {"action": "chop", "target": "0"},
                (2, "B"): {"action": "chop", "target": "1"},
                (3, "A"): {"action": "build", "target": "bridge"},
                (3, "B"): {"action": "chop", "target": "2"},
                (4, "A"): {"action": "chop", "target": "3"},
                (4, "B"): {"action": "build", "target": "bridge", "steps": 2},
                (6, "A"): {"action": "build", "target": "bridge"},
                (7, "B"): {"action": "go", "target": "east"},
            }
        )
        sim = camp(model)
        self.assertEqual(sim.observe("A")["seen"]["distances"]["east"], 4)
        await sim.run(6)
        trace = sim.snapshot()
        self.assertEqual(
            [f["state"]["bridge"] for f in trace["frames"]], [0, 0, 1, 2, 3, 4]
        )
        self.assertEqual(
            trace["frames"][0]["outcomes"]["A"]["reason"], "invalid_action"
        )
        self.assertEqual(sim.observe("A")["seen"]["distances"]["east"], 1)
        await sim.run(1)
        self.assertEqual(sim.state["people"]["B"]["place"], "east")
        self.assertTrue(all(p["wood"] == 0 for p in sim.state["people"].values()))

    async def test_idle_environment_gift_and_box(self):
        model = Script(
            {
                (1, "A"): {"action": "store", "target": "food"},
                (2, "B"): {"action": "take", "target": "food"},
                (3, "B"): {"action": "give", "target": "A"},
                (4, "A"): {"action": "eat"},
            }
        )
        sim = camp(model)
        await sim.run(4)
        trace = sim.snapshot()
        self.assertEqual(
            [f["state"]["box"]["food"] for f in trace["frames"]], [1, 0, 0, 0]
        )
        self.assertEqual(summary(trace)["food_given"], 1)
        self.assertEqual(summary(trace)["food_eaten"], {"A": 1, "B": 0, "far": 0})
        sleepy = Script({(1, "A"): {"action": "wait", "steps": 5}})
        sim = Simulation(world=Forest(), agents=[Agent(name="A")], model=sleepy)
        await sim.run(4)
        trace = sim.snapshot()
        self.assertTrue(any(not f["decisions"] for f in trace["frames"]))
        idle = next(f for f in trace["frames"] if not f["decisions"])
        before = trace["frames"][idle["step"] - 2]["state"]
        self.assertNotEqual(before["animals"], idle["state"]["animals"])
        self.assertTrue(idle["state"]["nature"])
        self.assertGreater(
            sim.state["people"]["A"]["hunger"],
            trace["initial"]["people"]["A"]["hunger"],
        )

    async def test_failures_are_not_waits_and_cancel_does_not_settle(self):
        sim = camp(
            Script(
                {
                    (1, "A"): Reply(finish="refusal"),
                    (1, "B"): ModelError("timeout"),
                    (1, "far"): {"action": "hack"},
                }
            )
        )
        await sim.run(1)
        trace = sim.snapshot()
        counts = summary(trace)
        self.assertEqual(counts["decision_failures"], {"refusal": 1, "timeout": 1})
        self.assertEqual(counts["action_failures"], {"invalid_action": 1})
        self.assertEqual(counts["actions"], {})
        entered = asyncio.Event()

        class Blocked:
            async def complete(self, request):
                entered.set()
                await asyncio.Event().wait()

        sim = camp(Blocked(), concurrency=1)
        task = asyncio.create_task(sim.run(10))
        await entered.wait()
        with self.assertRaises(RuntimeError):
            await sim.run(1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(sim.step, 0)
        self.assertEqual(sim.snapshot()["budget"]["rounds"], 1)

    async def test_read_tools_pause_resume_and_charges(self):
        @tool
        def query() -> int:
            return 7

        class Query:
            async def complete(self, request):
                if request.messages[-1].role == "tool":
                    self.answer = request.messages[-1].text
                    sim.pause()
                    return Reply('{"action":"wait"}', tokens=1)
                return Reply(tool_calls=(ToolCall("q", "query", "{}"),), tokens=1)

        reader = Query()
        grant = Budget(rounds=3, tool_calls=1)
        roster = [Agent(name="A", model=reader, tools=[query])]
        sim = Simulation(world=Orchard(), agents=roster, budget=grant)
        await sim.run(5)
        first = sim.snapshot()
        self.assertEqual(
            (reader.answer, sim.step, first["budget"]["calls"]), ("7", 1, 1)
        )
        self.assertEqual(first["budget"]["rounds"], 2)
        restored = Simulation(world=Orchard(), agents=roster, budget=grant)
        restored.replay(first)
        await restored.run(2)
        after = restored.snapshot()
        self.assertEqual(after["budget"]["rounds"], 3)
        self.assertEqual(after["budget"]["calls"], 1)
        self.assertEqual(after["frames"][-1]["decisions"]["A"]["reason"], "budget")
        restored.stop()
        with self.assertRaises(RuntimeError):
            await restored.run(1)

        @tool(writes=True)
        def save() -> int:
            return 1

        with self.assertRaises(ValueError):
            Simulation(world=Orchard(), agents=[Agent(name="A", tools=[save])])

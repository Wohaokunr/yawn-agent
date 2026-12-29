import json
import unittest

from examples.werewolf import Offline, Village
from yawn_agent import ModelError, ModelRequest, Reply


class Werewolf(unittest.IsolatedAsyncioTestCase):
    async def test_private_views_and_public_verdict(self):
        class Observer(Offline):
            async def complete(self, request: ModelRequest) -> Reply:
                # Inspect exactly what a provider would receive, including old turns.
                views = [
                    json.loads(m.text) for m in request.messages if m.role == "user"
                ]
                current = views[-1]
                for view in views:
                    self_seat = view["座位"]
                    assert self_seat == current["座位"] and self_seat in view["存活"]
                    assert ("查验" in view) == (view["身份"] == "预言家")
                    assert ("狼队" in view) == (view["身份"] == "狼人")
                    if view["阶段"] == "袭击":
                        assert not set(view["候选"]).intersection(view["狼队"])
                    elif view["阶段"] != "守护":
                        assert self_seat not in view["候选"]
                if current["阶段"] == "投票":
                    assert not any(s.startswith("投票") for s in current["新增公报"])
                return await super().complete(request)

        for seed, expected in ((7, "狼人"), (1, "好人"), (8, "平局")):
            with self.subTest(seed=seed):
                lines = []
                game = Village(Observer(seed), seed, lines.append)
                self.assertEqual(await game.play(), expected)
                self.assertEqual(lines[:-2], game.public)
                self.assertTrue(lines[-2].startswith("亮牌"))
                self.assertLessEqual(game.budget.rounds, 120)
                self.assertEqual(game.winner() or "平局", expected)

    async def test_same_night_guard_and_private_inspection(self):
        class Night:
            async def complete(self, request: ModelRequest) -> Reply:
                view = json.loads(request.messages[-1].text)
                target = view["候选"][0]
                if view["阶段"] == "查验":
                    if view["查验"]:
                        assert wolf not in view["候选"]
                    else:
                        target = wolf
                if view["阶段"] == "袭击":
                    target = victim
                if view["阶段"] == "守护" and victim in view["候选"]:
                    target = victim
                return Reply(json.dumps({"target": target}))

        game = Village(Night(), 7, lambda _: None)
        wolf = game.living("狼人")[0]
        victim = game.living("村民")[0]
        await game.night()
        self.assertIn(victim, game.alive)
        self.assertEqual(game.checks, {wolf: "狼人"})
        self.assertEqual(game.public, ["天亮了，昨夜平安。"])
        await game.night()
        self.assertNotIn(victim, game.alive)
        self.assertNotEqual(game.guard, victim)

    async def test_illegal_last_vote_does_not_publish_partial_ballot(self):
        class InvalidVote(Offline):
            async def complete(self, request: ModelRequest) -> Reply:
                if request.messages[-1].text.startswith("Invalid argument"):
                    return Reply('{"target":99}')
                view = json.loads(request.messages[-1].text)
                if view["阶段"] == "投票" and view["座位"] == 7:
                    return Reply('{"target":99}')
                return await super().complete(request)

        game = Village(InvalidVote(7), 7, lambda _: None)
        before = game.alive.copy()
        with self.assertRaisesRegex(ModelError, "invalid_output"):
            await game.council()
        self.assertEqual(game.alive, before)
        self.assertFalse(any(s.startswith("投票") for s in game.public))
        self.assertEqual(game.budget.rounds, 7 + 7 + 1)

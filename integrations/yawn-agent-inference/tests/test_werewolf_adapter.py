"""Exercise the live game path with only the provider transport replaced."""

import json
import runpy
import unittest
from collections import defaultdict
from pathlib import Path

from yawn_agent import Message, ModelRequest
from yawn_inference import Client, Completion, InferenceError, Request, Route

from yawn_agent_inference import InferenceModel


class WerewolfAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_match_over_one_client(self):
        script = Path(__file__).resolve().parents[3] / "examples/werewolf.py"
        if not script.is_file():
            self.skipTest("The game is part of the core source distribution")
        demo = runpy.run_path(str(script))
        model = demo["Offline"](4)
        exchanges: list[tuple[Request, str]] = []

        class Transport:
            async def complete(self, route, request, timeout):
                rows = tuple(Message(m["role"], m["content"]) for m in request.messages)
                # Force a rejected decision before the first successful turn.
                text = (
                    (await model.complete(ModelRequest(rows))).content
                    if exchanges
                    else '{"target":0,"speech":"private-invalid"}'
                )
                exchanges.append((request, text))
                return Completion(text, usage={"total_tokens": 3})

        lines = []
        async with Client(
            {"default": Route("m", "https://example.invalid", "k")},
            transport=Transport(),
        ) as client:
            game = demo["Village"](InferenceModel(client), 4, lines.append, live=True)
            recipient = game.living("狼人")[1]
            self.assertEqual(await game.play(), game.winner() or "平局")
            with self.assertRaisesRegex(InferenceError, "revoked"):
                await client.complete(exchanges[0][0])

        self.assertEqual(lines[:-2], game.public)
        self.assertNotIn("狼队私信", str(lines))
        self.assertEqual(game.budget.rounds, len(exchanges))
        self.assertEqual(game.budget.tokens, 3 * len(exchanges))
        histories = defaultdict(list)
        recipients = set()
        for index, (request, text) in enumerate(exchanges):
            self.assertEqual(request.max_tokens, 384)
            self.assertFalse(request.tools)
            users = [m["content"] for m in request.messages if m["role"] == "user"]
            (view,) = [json.loads(row) for row in users if row.startswith("{")]
            seat = view["座位"]
            self.assertEqual(view["身份"], game.roles[seat])
            self.assertEqual("狼队" in view, game.roles[seat] == "狼人")
            self.assertEqual("查验" in view, game.roles[seat] == "预言家")
            if view["阶段"] == "投票":
                ballots = [row for row in users if row.startswith("投票　")]
                self.assertEqual(len(ballots), view["第几天"] - 1)
            if any(row.startswith("狼队私信") for row in users):
                recipients.add(seat)
            previous = [
                m["content"] for m in request.messages if m["role"] == "assistant"
            ]
            self.assertEqual(previous, histories[seat])
            self.assertNotIn("private-invalid", str(request.messages))
            if index:
                histories[seat].append(text)
        self.assertEqual(recipients, {recipient})
        self.assertEqual(histories.keys(), game.roles.keys())

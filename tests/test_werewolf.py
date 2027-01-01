import asyncio
import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from examples.werewolf import Save, Village
from tests.scenarios.werewolf import Offline
from yawn_agent import Message, ModelError, ModelRequest, Reply


class AuditedGame(Village):
    """Private synthetic audit of provider input and accepted decisions."""

    def __init__(self, path: Path, stop: int = 0):
        self.log = path.with_suffix(".jsonl")
        self.stop = stop
        resume = path.exists()

        class Player(Offline):
            async def complete(player, request):
                reply = await super().complete(request)
                self.audit("request", [(m.role, m.text) for m in request.messages])
                return Reply(reply.content, tokens=3)

        super().__init__(
            Player(7),
            7,
            lambda line: self.audit("emit", line),
            save=Save(path, resume=resume),
            resume=resume,
        )

    def audit(self, *row):
        with self.log.open("a", encoding="utf-8") as out:
            print(json.dumps(row), file=out)

    def record(self, seat, result):
        super().record(seat, result)
        self.audit("accepted", seat, self.team[seat].snapshot()["messages"])
        if self.stop and self.phase == "投票" and len(self.moves) == self.stop:
            print("ready", flush=True)
            threading.Event().wait()


class Werewolf(unittest.IsolatedAsyncioTestCase):
    def test_recreated_path_does_not_restore_a_stale_owner(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "game.db"
            first = Save(path)
            stale = Village(Offline(1), 1, save=first)
            path.rename(path.with_suffix(".old"))
            second = Save(path)
            current = Village(Offline(7), 7, save=second)
            self.assertFalse(first.current())
            with self.assertRaisesRegex(ModelError, "其他裁判"):
                stale.commit()
            self.assertTrue(second.current())
            _, account = Save(path, resume=True).load()
            self.assertEqual(account["id"], current.budget.id)

    async def test_interruption_on_either_side_of_first_speech_commit(self):
        reference = Village(Offline(7), 7, lambda _: None)
        await reference.play()

        async def verify(committed):
            class Fault(Save):
                def write(self, account, state=None):
                    if state and state["phase"] == "讨论" and state["moves"]:
                        if committed:
                            super().write(account, state)
                        raise OSError("interrupted")
                    super().write(account, state)

            with TemporaryDirectory() as folder:
                path = Path(folder) / "village.db"
                old = Village(Offline(7), 7, lambda _: None, save=Fault(path))
                with self.assertRaisesRegex(OSError, "interrupted"):
                    await old.play()
                self.assertFalse(old.moves or old.suspects)
                self.assertFalse(any("号质疑" in row for row in old.public))
                self.assertFalse(
                    any(
                        msg.text == "第1天发言"
                        for seat in old.team
                        for msg in old.team[seat].messages
                    )
                )
                if committed:
                    with self.assertRaisesRegex(ModelError, "其他裁判"):
                        old.commit()
                saved, usage = Save(path, resume=True).load()
                self.assertEqual(usage["rounds"], old.budget.rounds)
                self.assertEqual(len(saved["moves"]), int(committed))
                self.assertEqual(len(saved["public"]), len(old.public) + int(committed))
                new = Village(
                    Offline(7),
                    7,
                    lambda _: None,
                    save=Save(path, resume=True),
                    resume=True,
                )
                await new.play()
                self.assertEqual(new.public, reference.public)
                self.assertEqual(
                    new.budget.rounds, reference.budget.rounds + (not committed)
                )
                self.assertEqual(
                    [new.team[i].messages for i in sorted(new.team)],
                    [reference.team[i].messages for i in sorted(reference.team)],
                )

        await verify(False)
        await verify(True)

    async def test_private_views_and_public_verdict(self):
        class Observer(Offline):
            async def complete(self, request: ModelRequest) -> Reply:
                # Inspect exactly what a provider would receive, including old turns.
                views = [
                    json.loads(m.text)
                    for m in request.messages
                    if m.role == "user" and m.text.startswith("{")
                ]
                assert len(views) == 1
                current = views[-1]
                text = "\n".join(m.text for m in request.messages)
                if current["身份"] != "狼人":
                    assert "狼队私信" not in text
                assert request.on_text is None
                assert not any(m.continuation is not None for m in request.messages)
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
                    today = text.rsplit(f"第 {current['第几天']} 夜", 1)[-1]
                    assert "投票　" not in today
                return await super().complete(request)

        for seed, expected in (
            (7, "狼人"),
            (1, "好人"),
            (8, "狼人"),
            (4, "好人"),
            (279, "狼人"),
            (470, "平局"),
        ):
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

    async def test_repair_has_specific_feedback_without_exposing_draft(self):
        class Mistake(Offline):
            async def complete(self, request):
                last = request.messages[-1].text
                if last.startswith("Invalid argument"):
                    assert "$.target (candidate)" in last and "99" not in last
                    assert not request.tools
                    return await super().complete(request)
                return Reply('{"target":99}')

        game = Village(Mistake(7), 7, lambda _: None)
        seat = game.living("狼人")[0]
        result = await game.ask(seat, "袭击", {1, 3})
        self.assertIn(result.target, {1, 3})
        self.assertEqual(game.budget.rounds, 2)
        history = game.team[seat].snapshot()["messages"]
        self.assertEqual(len(history), 2)
        self.assertNotIn("Invalid argument", str(history))
        self.assertNotIn("狼队", str(history))

    async def test_process_loss_during_secret_ballot_and_stale_owner(self):
        script = """
import asyncio, sys
from pathlib import Path
from tests.test_werewolf import AuditedGame
asyncio.run(AuditedGame(Path(sys.argv[1]), int(sys.argv[2])).play())
"""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "game.db"
            previous = {}
            pending = []
            for stop, expected in [(2, 16), (5, 20)]:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    script,
                    str(path),
                    str(stop),
                    cwd=Path(__file__).resolve().parents[1],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    assert proc.stdout
                    marker = await asyncio.wait_for(proc.stdout.readline(), 15)
                    self.assertEqual(marker.strip(), b"ready")
                finally:
                    if proc.returncode is None:
                        proc.kill()
                    await proc.wait()
                saved, account = Save(path, resume=True).load()
                self.assertEqual(account["rounds"], expected)
                self.assertEqual(account["tokens"], 3 * expected)
                self.assertEqual(len(saved["moves"]), stop)
                self.assertTrue(previous.items() <= saved["moves"].items())
                previous = saved["moves"]
                pending.extend(set(saved["seats"]) - set(previous))
            self.assertFalse(any(line.startswith("投票") for line in saved["public"]))
            for seat, session in saved["seats"].items():
                self.assertEqual(session["scope"], f"{account['id']}/seat/{seat}")
                if seat not in {"2", "4"}:
                    self.assertNotIn("狼队私信", str(session))
                self.assertNotIn('"身份"', str(session))
                self.assertNotIn("continuation", str(session))

            with self.assertRaisesRegex(ValueError, "模型目标"):
                Village(
                    Offline(7),
                    7,
                    save=Save(path, resume=True),
                    resume=True,
                    destination="other",
                )
            stale, game = AuditedGame(path), AuditedGame(path)
            assert stale.save
            with self.assertRaisesRegex(ValueError, "不可刷新"):
                stale.save.load()
            with self.assertRaisesRegex(ValueError, "独立"):
                Village(Offline(7), 7, save=stale.save)
            with self.assertRaisesRegex(ModelError, "其他裁判"):
                stale.commit()
            reference = AuditedGame(path.with_name("reference.db"))
            self.assertEqual(await game.play(), await reference.play())
            self.assertEqual(game.public, reference.public)
            self.assertEqual(game.alive, reference.alive)
            for seat in game.team:
                self.assertEqual(
                    game.team[seat].messages, reference.team[seat].messages
                )

            def records(game, kind):
                return [
                    line
                    for line in game.log.read_text(encoding="utf-8").splitlines()
                    if json.loads(line)[0] == kind
                ]

            self.assertCountEqual(
                records(game, "accepted"), records(reference, "accepted")
            )
            # Six simultaneous votes. Four then one unaccepted replies must be recomputed.
            sent = records(game, "request")
            original = records(reference, "request")
            votes = {}
            for row in original:
                view = json.loads(json.loads(row)[1][-1][1])
                if view["第几天"] == 1 and view["阶段"] == "投票":
                    votes[str(view["座位"])] = row
            self.assertCountEqual(sent, original + [votes[seat] for seat in pending])
            self.assertEqual(len(sent), reference.budget.rounds + 5)
            self.assertEqual(
                (game.budget.rounds, game.budget.tokens), (len(sent), 3 * len(sent))
            )
            lines = records(game, "emit")
            self.assertEqual(lines[:-1], records(reference, "emit")[:-1])
            self.assertEqual(json.loads(lines[-1])[1], f"共 {len(sent)} 次推理，含修正")
            finished = AuditedGame(path)
            await finished.play()
            self.assertEqual(finished.budget.rounds, game.budget.rounds)
            self.assertEqual(finished.public, game.public)
            self.assertEqual(records(finished, "emit"), lines)

    async def test_timeout_and_cancellation_preserve_completed_decisions(self):
        class Block(Offline):
            async def complete(self, request):
                view = json.loads(request.messages[-1].text)
                if view["阶段"] == "投票" and view["座位"] == 7:
                    await asyncio.Event().wait()
                return await super().complete(request)

        for cancel in (True, False):
            with TemporaryDirectory() as folder:
                path = Path(folder) / "game.db"
                game = Village(
                    Block(7),
                    7,
                    lambda _: None,
                    save=Save(path),
                    timeout=60 if cancel else 0.3,
                )
                task = asyncio.create_task(game.play())
                if cancel:
                    while len(game.moves) < 5 and not task.done():
                        await asyncio.sleep(0.005)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    with self.assertRaisesRegex(ModelError, "timeout"):
                        await task
                self.assertEqual(set(game.moves), game.alive - {7})
                restored = Village(
                    Offline(7),
                    7,
                    lambda _: None,
                    save=Save(path, resume=True),
                    resume=True,
                )
                self.assertEqual(restored.moves, game.moves)
                self.assertEqual(await restored.play(), "狼人")
                self.assertEqual(restored.budget.rounds, 20)

    async def test_strategy_uses_official_ballots_and_direct_claims_only(self):
        player = Offline(7)
        view = {
            "阶段": "发言",
            "座位": 1,
            "第几天": 3,
            "今日指认": {},
            "候选": [2, 3],
            "查验": {4: "好人"},
        }

        async def move(*notices):
            rows = (*notices, json.dumps(view))
            reply = await player.complete(
                ModelRequest(tuple(Message("user", row) for row in rows))
            )
            return json.loads(reply.content)

        questions = "3 号质疑 4 号　你说自己是预言家，解释一下。2→1 2→1"
        self.assertEqual(await move(questions), await move())
        claim = "3 号质疑 4 号　我跳预言家，昨晚查了 4 号，是狼。"
        contradiction = await move(questions, claim)
        self.assertEqual(contradiction["target"], 3)
        self.assertIn("查验矛盾", contradiction["speech"])
        repeated = await move("投票　2→1　3→2", "投票　2→1　3→2")
        self.assertEqual(repeated["target"], 2)
        self.assertIn("投过我 2 次", repeated["speech"])

    async def test_resume_at_wolf_offer_statement_and_final_commit(self):
        reference = Village(Offline(7), 7, lambda _: None)
        await reference.play()
        script = """
import asyncio, os, sys
from pathlib import Path
from examples.werewolf import Save, Village
from tests.scenarios.werewolf import Offline
class Interrupt(Save):
    def write(self, account, state=None):
        super().write(account, state)
        if state and state["phase"] == sys.argv[2] and (
            len(state["moves"]) == 1 or len(state["suspects"]) == 2 or state["phase"] == "结束"
        ):
            os._exit(31)
asyncio.run(Village(Offline(7),7,save=Interrupt(Path(sys.argv[1]))).play())
"""
        for phase in ("夜晚", "讨论", "结束"):
            with self.subTest(phase=phase), TemporaryDirectory() as folder:
                path = Path(folder) / "game.db"
                proc = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-c", script, str(path), phase],
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 31, proc.stderr)
                game = Village(
                    Offline(7),
                    7,
                    lambda _: None,
                    save=Save(path, resume=True),
                    resume=True,
                )
                self.assertEqual(game.phase, phase)
                await game.play()
                self.assertEqual(game.public, reference.public)
                self.assertEqual(game.budget.rounds, reference.budget.rounds)
                self.assertEqual(game.alive, reference.alive)

    async def test_takeover_during_inference_fences_previous_seat(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "game.db"

            class Replace(Offline):
                async def complete(self, request):
                    Village(
                        Offline(7),
                        7,
                        lambda _: None,
                        save=Save(path, resume=True),
                        resume=True,
                        live=True,
                    )
                    assert request.current is not None
                    assert not await request.current()
                    return await super().complete(request)

            old = Village(Replace(7), 7, lambda _: None, save=Save(path), live=True)
            with self.assertRaisesRegex(ModelError, "revoked"):
                await old.play()
            saved, usage = Save(path, resume=True).load()
            self.assertEqual((saved["moves"], usage["rounds"]), ({}, 1))
            self.assertIsNone(usage["tokens"])
            self.assertEqual(saved["public"], ["第 1 夜"])
            self.assertFalse(old.moves)

    def test_incompatible_or_cross_seat_record_cannot_take_over(self):
        for mismatch in ("version", "owner", "rules"):
            with self.subTest(mismatch=mismatch), TemporaryDirectory() as folder:
                path = Path(folder) / "game.db"
                store = Save(path)
                game = Village(Offline(7), 7, lambda _: None, save=store)
                state, _ = Save(path, resume=True).load()
                if mismatch == "version":
                    state["version"] = 1
                elif mismatch == "rules":
                    state["rules"] = "old policy"
                else:
                    seats = state["seats"]
                    seats["1"], seats["2"] = seats["2"], seats["1"]
                store.write(game.budget, state)
                with self.assertRaises(ValueError):
                    Village(Offline(7), 7, save=Save(path, resume=True), resume=True)
                self.assertTrue(store.current())

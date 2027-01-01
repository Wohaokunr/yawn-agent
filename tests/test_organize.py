"""Use only temporary, explicitly owned subprocesses and synthetic target files."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import yawn_agent
from tests.scenarios.organize import APPROVED, NAMES, Job, fixture, organize
from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Checkpoint,
    Reply,
    SharedBudget,
    ToolCall,
    Wait,
    tool,
)

CHILD = """
import asyncio, sys, threading
from pathlib import Path
sys.path.insert(0, sys.argv.pop())
from tests.scenarios.organize import organize
import yawn_agent

folder, point, previous, installed = sys.argv[1:]
assert Path(yawn_agent.__file__).resolve() == Path(installed)
def notify(event):
    if event == point:
        Path(folder, "sync").touch()
        threading.Event().wait()
print(asyncio.run(organize(Path(folder), start=not Path(folder, 'jobs.db').exists(),
                           fail=point=='model_failed', previous=previous, notify=notify)))
"""


def owner(folder):
    with closing(sqlite3.connect(folder / "jobs.db")) as db:
        return db.execute("SELECT owner FROM job").fetchone()[0]


def child(folder, point="", previous="", concurrent=None):
    # Mark a synchronous boundary, then forcibly stop only this process.
    marker = folder / "sync"
    marker.unlink(missing_ok=True)
    with subprocess.Popen(
        [
            sys.executable,
            *(["-I"] if sys.flags.isolated else []),
            "-c",
            CHILD,
            str(folder),
            point,
            previous,
            str(Path(yawn_agent.__file__).resolve()),
            str(Path(__file__).resolve().parents[1]),
        ],
        cwd=folder if sys.flags.isolated else Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONUTF8": "1"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
    ) as proc:
        try:
            if point:
                end = monotonic() + 15
                while not marker.exists():
                    if proc.poll() is not None:
                        raise AssertionError(proc.communicate()[0])
                    if monotonic() > end:
                        raise TimeoutError(point)
                    sleep(0.01)
                if concurrent:
                    concurrent()
                proc.kill()
                proc.wait(10)
                return owner(folder)
            output = proc.communicate(timeout=15)[0]
            if proc.returncode:
                raise AssertionError(output)
            return output.strip()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)


class ProcessRecovery(unittest.TestCase):
    def check_delivery(self, folder, previous="", point=""):
        reply = child(folder, previous=previous)
        manifest = json.loads(reply)
        self.assertEqual((folder / "manifest.json").read_text(encoding="utf-8"), reply)
        self.assertEqual(manifest["kept"], ["keep.txt"])
        self.assertEqual(manifest["moved"].keys(), APPROVED)
        self.assertEqual(manifest["calls"], 4 if point == "claimed" else 3)
        self.assertEqual(
            manifest["rounds"], 3 if point in {"model_failed", "claimed"} else 2
        )
        self.assertEqual(
            manifest["tokens"], {"model_failed": 5, "claimed": 6}.get(point, 4)
        )
        for name in NAMES:
            dst = folder / "archive" / name if name in APPROVED else folder / name
            self.assertEqual(dst.read_text(encoding="utf-8"), f"synthetic {name}")
            self.assertEqual((folder / name).exists(), name not in APPROVED)
        log = folder / "archive" / "operations.jsonl"
        entries = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        for status in ("dispatched", "committed"):
            calls = [
                (r["name"], r["operation"]) for r in entries if r["status"] == status
            ]
            self.assertCountEqual(calls, manifest["moved"].items())
        with closing(sqlite3.connect(folder / "jobs.db")) as db:
            self.assertEqual(
                db.execute("SELECT owner,phase,body FROM job").fetchone(),
                ("", "sent", ""),
            )

    def test_process_boundaries_and_independent_target(self):
        for point in (
            "",
            "before_claim",
            "claimed",
            "moved",
            "model_failed",
            "ready",
            "delivered",
        ):
            with self.subTest(point=point), TemporaryDirectory() as name:
                folder = Path(name)
                fixture(folder)
                previous = child(folder, point) if point else ""
                if point in {"claimed", "moved"}:
                    with closing(sqlite3.connect(folder / "jobs.db")) as db:
                        raw = json.loads(
                            db.execute("SELECT body FROM job").fetchone()[0]
                        )
                    intent = raw["writes"][-1]
                    self.assertEqual(intent["status"], "unknown")
                    self.assertTrue(
                        intent["id"]
                        and intent["reference"].startswith("archive/notes.txt@")
                    )
                    self.assertEqual(len(raw["operations"]), 1)
                    self.assertEqual(
                        (folder / "archive/notes.txt").exists(), point == "moved"
                    )
                if point == "model_failed":
                    with closing(sqlite3.connect(folder / "jobs.db")) as db:
                        raw = json.loads(
                            db.execute("SELECT body FROM job").fetchone()[0]
                        )
                    self.assertEqual(
                        [w["status"] for w in raw["writes"]], ["success", "success"]
                    )
                    self.assertEqual(raw["rounds"], 2)
                if point in {"delivered", "ready"}:
                    self.assertEqual(
                        (folder / "manifest.json").exists(), point == "delivered"
                    )
                self.check_delivery(folder, previous, point)

    def test_missing_proof_pauses_then_only_verified_move_continues(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            fixture(folder)
            previous = child(folder, "moved")
            log = folder / "archive" / "operations.jsonl"
            evidence = log.read_bytes()
            log.unlink()
            operation = json.loads(evidence.splitlines()[0])["operation"]
            self.assertEqual(
                child(folder, previous=previous), f"Verify operation {operation}"
            )
            self.assertFalse(log.exists())
            self.assertFalse((folder / "manifest.json").exists())
            log.write_bytes(evidence)
            self.check_delivery(folder)

    def test_only_one_recoverer_can_advance_and_owner_can_itself_die(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            fixture(folder)
            old = child(folder, "moved")

            def rival():
                with closing(sqlite3.connect(folder / "jobs.db")) as db:
                    with self.assertRaisesRegex(ValueError, "Unavailable"):
                        Job(db, print).claim(old)
                    with self.assertRaisesRegex(ValueError, "Unavailable"):
                        Job(db, print, "other").claim(owner(folder))

            replacement = child(folder, "owned", old, rival)
            self.assertNotEqual(old, replacement)
            self.check_delivery(folder, replacement)

    def test_storage_rejection_before_dispatch_and_revoked_or_expired_owner(self):
        def reject(event):
            if event == "before_claim":
                raise OSError("simulated disk failure")

        with TemporaryDirectory() as name:
            folder = Path(name)
            fixture(folder)
            with self.assertRaises(OSError):
                asyncio.run(organize(folder, start=True, notify=reject))
            self.assertFalse(list((folder / "archive").iterdir()))
            with closing(sqlite3.connect(folder / "jobs.db")) as db:
                first = Job(db, print)
                _, _, state = first.claim(owner(folder))
                assert state
                with self.assertRaisesRegex(ValueError, "Already claimed"):
                    first.claim(first.owner)
                self.assertFalse(state.writes)
                second = Job(db, print)
                second.claim(first.owner)
                with self.assertRaisesRegex(ValueError, "Superseded"):
                    first.save(state)
                second.update("expires=0")
                self.assertFalse(second.live())
                with self.assertRaisesRegex(ValueError, "Unavailable"):
                    Job(db, print).claim(second.owner)
                second.clear()
                with self.assertRaises(ValueError):
                    second.save(state)
                self.assertFalse(db.execute("SELECT 1 FROM job").fetchone())


class Binding(unittest.IsolatedAsyncioTestCase):
    async def test_format_guard_tighter_budget_and_no_forged_parent(self):
        calls = []

        @tool(version="1")
        def read():
            calls.append("read")
            return "ok"

        class Offline:
            async def complete(self, request):
                if request.messages[-1].role == "tool":
                    return Reply("ok", tokens=1)
                return Reply(tool_calls=(ToolCall("read", "read", "{}"),), tokens=2)

        def review(_):
            return Wait("confirm", "read?", "fixture-v1")

        agent = Agent(Offline(), (read,), Budget(rounds=5, tokens=10))
        session = agent.session(review=review)
        (pending,) = (await session.run("read")).waiting
        state = session.checkpoint
        assert state
        data = json.loads(state.dumps(lambda s: not s.shared_id and not s.parent_id))
        self.assertEqual(data["format"], 3)
        for version in (None, 1, 2, 4, True):
            if version is None:
                data.pop("format")
            else:
                data["format"] = version
            with self.assertRaisesRegex(ValueError, "incompatible"):
                Checkpoint.load(
                    json.dumps(data), lambda *_: self.fail("invalid claimed")
                )
        smaller = Agent(Offline(), (read,), Budget(rounds=2, tokens=3))
        resumed = smaller.session(review=review, checkpoint=state)
        result = await resumed.resume({pending.id: True})
        self.assertEqual((result.rounds, result.tokens, result.text), (2, 3, "ok"))
        with self.assertRaises(ValueError):
            await session.resume({pending.id: True})
        self.assertEqual(calls, ["read"])

        account = SharedBudget(Budget())
        leader = AgentRun(agent, shared=account, review=review)
        worker = leader.child(agent, allowed_tools=frozenset({"read"}))
        (request,) = (await worker.run("read")).waiting
        for shared in (account, SharedBudget(account.limit)):
            other = AgentRun(agent, shared=shared, review=review)
            with self.assertRaises(ValueError):
                await other.child(
                    agent,
                    allowed_tools=frozenset({"read"}),
                    checkpoint=worker.session.checkpoint,
                ).resume({request.id: True})
        self.assertEqual(calls, ["read"])

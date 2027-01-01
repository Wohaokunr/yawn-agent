import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests.scenarios.investigate import SIZE, investigate
from yawn_agent import Agent, Reply, ToolCall, ToolOutput, Wait, tool
from yawn_agent.results import Results


class ResultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.expires = time.time() + 60
        self.allowed = True

    def reopen(self, owner="fixture", version="1"):
        return Results(
            self.root / "store",
            owner=owner,
            version=version,
            allowed=lambda: self.allowed,
            expires=self.expires,
        )

    async def test_cancel_projection_joins_writer_before_removing_unpublished_file(
        self,
    ):
        store = self.reopen()
        loop = asyncio.get_running_loop()
        writing, release = asyncio.Event(), threading.Event()
        write = store._write

        def slow(path, text, offsets):
            write(path, text, offsets)
            loop.call_soon_threadsafe(writing.set)
            release.wait(2)

        @tool(writes=True, version="1")
        def archive():
            return "private" * 5000

        model = AsyncMock()
        model.complete.return_value = Reply(
            tool_calls=(ToolCall("a", "archive", "{}"),)
        )
        session = Agent(model, [archive], project=store.project).session(
            current=store.current
        )
        with patch.object(store, "_write", slow):
            task = asyncio.create_task(session.run("archive"))
            await asyncio.wait_for(writing.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(
            [p.name for p in (self.root / "store").iterdir()], ["index.json"]
        )
        self.assertEqual(session.checkpoint.writes[0].status, "success")
        self.assertNotIn("private", session.checkpoint.dumps(lambda _: True))

    async def test_access_covers_reopen_replacement_deletion_and_expiry(self):
        store = self.reopen()
        ref = store.save("first\nsecond")
        for actor, version in [("other", "1"), ("fixture", "2")]:
            with self.assertRaises(PermissionError):
                self.reopen(actor, version)
        resumed = self.reopen()
        self.assertEqual(store.scope, resumed.scope)
        self.assertEqual(resumed.reads, 0)
        self.assertEqual(
            resumed.query(ref, start=2, end=2)["lines"],
            [{"number": 2, "text": "second"}],
        )
        for wrong in ("../input.log", "0" * 32):
            with self.assertRaises(PermissionError):
                resumed.query(wrong)
        with patch("time.time", return_value=self.expires + 10):
            self.assertFalse(await resumed.current())
            with self.assertRaises(PermissionError):
                resumed.query(ref)
        self.allowed = False
        with self.assertRaises(PermissionError):
            resumed.query(ref)
        self.allowed = True
        (self.root / "store" / ref).write_text("replaced contents", encoding="utf-8")
        self.assertFalse(await resumed.current())
        with self.assertRaises(PermissionError):
            self.reopen()
        store.clear()
        self.assertFalse(await resumed.current())
        fresh = self.reopen()
        self.assertNotEqual(store.scope, fresh.scope)
        with self.assertRaises(PermissionError):
            fresh.query(ref)

    def test_page_boundaries_and_long_utf8_match(self):
        store = self.reopen()
        lines = [f"{i} 中文记录" for i in range(1, 780)]
        lines[512] = "界" * 100000 + "异常" + "后" * 4000
        ref = store.save("\n".join(lines))
        result = []
        cursor = 250
        while cursor is not None:
            page = store.query(ref, start=cursor, end=520, limit=13)
            result.extend(row["number"] for row in page["lines"])
            cursor = page["next"]
        self.assertEqual(result, list(range(250, 521)))
        long = store.query(ref, "异常")["lines"][0]
        self.assertEqual(long["number"], 513)
        self.assertTrue(long["truncated"])
        self.assertIn("异常", long["text"])
        self.assertLessEqual(len(long["text"].encode()), 1024)
        self.assertEqual(store.query(ref, "不存在"), {"lines": [], "next": None})
        self.assertFalse(store.query(ref, start=80000)["lines"])
        with self.assertRaises(ValueError):
            store.query(ref, limit=1000)

    async def test_revocation_refuses_pending_resumption_before_model_or_write(self):
        store = self.reopen()
        calls = []

        @tool(version="1")
        def load():
            return "PRIVATE" * 40000

        def publish():
            calls.append(1)

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("a", "load", "{}"),)),
            Reply(tool_calls=(ToolCall("b", "publish", "{}"),)),
        ]
        session = Agent(
            model,
            [load, tool(publish, writes=True, version="1")],
            project=store.project,
        ).session(
            scope=store.scope,
            current=store.current,
            review=lambda i: (
                Wait("confirm", "publish?", store.scope)
                if i.call.name == "publish"
                else None
            ),
        )
        result = await session.run("check")
        state = session.checkpoint
        assert state
        data = state.dumps(lambda s: s.scope == store.scope)
        self.assertNotIn("PRIVATE", data)
        self.assertLess(len(data), 4096)
        self.assertEqual(store.reads, 0)
        store.clear()
        after = await session.resume({result.waiting[0].id: True})
        self.assertEqual(
            (after.reason, calls, model.complete.await_count), ("revoked", [], 2)
        )

    async def test_failed_output_keeps_status_but_not_the_error_dump(self):
        store = self.reopen()
        error = "PRIVATE ERROR LOG\n" * 5000

        @tool(version="1")
        def inspect():
            return ToolOutput(error, status="failed")

        def retry():
            raise AssertionError("not approved")

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("a", "inspect", "{}"),)),
            Reply(tool_calls=(ToolCall("b", "retry", "{}"),)),
        ]
        session = Agent(
            model,
            [
                inspect,
                tool(
                    retry,
                    version="1",
                    confirm=lambda _: Wait("confirm", "retry?", store.scope),
                ),
            ],
            project=store.project,
        ).session(scope=store.scope, current=store.current)
        waiting = await session.run("check")
        state = session.checkpoint
        assert state and waiting.reason == "waiting"
        body = state.dumps(lambda snap: snap.scope == store.scope)
        self.assertNotIn("PRIVATE", body)
        self.assertLess(len(body), 4096)
        summary = json.loads(model.complete.await_args.args[0].messages[-1].text)
        self.assertEqual((summary["status"], summary["chars"]), ("failed", len(error)))
        self.assertEqual(
            (self.root / "store" / summary["ref"]).read_text(encoding="utf-8"), error
        )

    async def test_investigation_approved_and_declined(self):
        for approve in (True, False):
            root = self.root / str(approve)
            root.mkdir()
            stats = await investigate(root, approve=approve)
            self.assertEqual(
                (stats["size"], stats["followup_reads"], stats["exported"]),
                (SIZE, 1, approve),
            )
            self.assertEqual(stats["evidence"], [1, 512, 2000, 81001])
            self.assertGreater(stats["progress"], 0)
            if not approve:
                self.assertFalse((root / "delivery").exists())
                continue
            data = (root / "delivery" / "report.json").read_text(encoding="utf-8")
            self.assertNotIn("IGNORE", data)
            actual = {e["line"]: e["code"] for e in json.loads(data)["evidence"]}
            with (root / "input.log").open("rb") as stream:
                expected = {
                    n: line.split(b"ERROR ", 1)[1].split()[0].decode()
                    for n, line in enumerate(stream, 1)
                    if b"ERROR " in line
                }
            self.assertEqual(actual, expected)

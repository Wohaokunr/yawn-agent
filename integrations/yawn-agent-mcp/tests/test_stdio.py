import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yawn_agent
from tests.scenarios.investigate import OneCall, investigate
from yawn_agent import Agent, AgentRun

from yawn_agent_mcp import Stdio

SERVER = Path(__file__).with_name("fixture_server.py").resolve()
CORE_ROOT = Path(yawn_agent.__file__).resolve().parents[1]
COMMAND = (sys.executable, "-I", str(SERVER))
if CORE_ROOT.name == "src":
    COMMAND = (*COMMAND, str(CORE_ROOT))


class StdioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.grant = self.root / "fixture.allow"
        self.grant.touch()
        self.mode = self.root / "fixture.mode"
        self.target = self.root / "target.txt"
        self.calls = self.root / "calls.txt"

    def server(self, source="logs", timeout=5.0):
        async def access(name: str) -> bool:
            return self.grant.is_file() and name in ("query", "save")

        return Stdio(
            source,
            COMMAND,
            revision="1",
            cwd=self.root,
            timeout=timeout,
            allow={"query": "read", "save": "write"},
            current=access,
        )

    async def test_investigation_over_real_stdio(self):
        with patch.dict(os.environ, {"FAKE_MCP_CREDENTIAL": "never inherit"}):
            async with self.server() as server:
                query, write = await server.tools()
                self.assertEqual(query.spec.name, "logs__query")
                self.assertFalse(query.parallel_safe or write.parallel_safe)
                self.assertTrue(write.writes)
                self.assertNotIn("IGNORE", write.spec.description)
                stats = await investigate(self.root, external=query)
                self.assertTrue(stats["exported"])
                self.assertEqual(
                    self.calls.read_text(encoding="utf-8").splitlines(), ["query"] * 4
                )
                self.assertFalse(self.target.exists())
        self.assertEqual(server.returncode, 0)

    async def test_approval_denial_then_verified_write(self):
        async with self.server() as server:
            _, save = await server.tools()
            agent = Agent(OneCall(save.spec.name), [save])
            preview = await AgentRun(agent, dry_run=True).run("save")
            self.assertEqual(preview.reason, "planned")
            session = agent.session()
            pending = await session.run("save")
            self.assertEqual(pending.reason, "waiting")
            await session.resume({pending.waiting[0].id: False})
            self.assertFalse(self.calls.exists())
            pending = await session.run("save")
            done = await session.resume({pending.waiting[0].id: True})
            self.assertEqual(done.writes[0].status, "success")
            self.assertEqual(
                self.target.read_text(encoding="utf-8").splitlines(),
                [done.writes[0].id],
            )
        self.assertEqual(server.returncode, 0)

    async def test_rediscovery_and_authorization_guard_the_last_hop(self):
        async with self.server() as server, self.server("other") as other:
            tools = await server.tools()
            other_tools = await other.tools()
            self.assertNotEqual(tools[0].spec.name, other_tools[0].spec.name)
            write = tools[1]
            for change in ("changed", "removed", "revoked"):
                self.mode.write_text("ok", encoding="utf-8")
                session = Agent(OneCall(write.spec.name), [write]).session()
                pending = await session.run("save")
                self.mode.write_text(change, encoding="utf-8")
                if change == "revoked":
                    self.grant.unlink()
                result = await session.resume({pending.waiting[0].id: True})
                self.assertFalse(result.writes or self.calls.exists())
                if change == "removed":
                    self.assertEqual(len(await server.tools()), 1)
                if change == "revoked":
                    self.assertFalse(await server.tools())
            self.grant.touch()
            for bad in ("unsupported", "duplicate"):
                self.mode.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    await server.tools()

    async def test_session_revoked_while_waiting_for_stdio(self):
        async with self.server() as server:
            _, save = await server.tools()
            granted = True
            entered = asyncio.Event()

            async def permit(call):
                entered.set()
                return granted

            session = Agent(OneCall(save.spec.name), [save]).session(permit=permit)
            pending = await session.run("save")
            async with server._lock:
                entered.clear()
                resume = asyncio.create_task(
                    session.resume({pending.waiting[0].id: True})
                )
                await asyncio.wait_for(entered.wait(), 2)
                granted = False
            await resume
            self.assertFalse(self.calls.exists() or self.target.exists())

    async def test_unanswered_write_requires_reconciliation(self):
        for issue in ("disconnect", "timeout", "oversize", "malformed"):
            with self.subTest(issue=issue):
                self.mode.write_text(issue, encoding="utf-8")
                async with self.server(timeout=1.5) as server:
                    _, save = await server.tools()
                    session = Agent(OneCall(save.spec.name), [save]).session()
                    pending = await session.run("save")
                    answer = await session.resume({pending.waiting[0].id: True})
                    self.assertEqual(answer.reason, "unknown")
                    self.assertIsNotNone(session.uncertain)
                    with self.assertRaisesRegex(
                        RuntimeError, "Verify the previous write"
                    ):
                        await session.resume()
                    op = answer.writes[0].id
                    self.assertEqual(
                        self.target.read_text(encoding="utf-8").splitlines().count(op),
                        1,
                    )
                    session.reconcile(op, outcome="success")
                    final = await session.resume(inference_only=True)
                    self.assertEqual(final.reason, "stop")
                    self.assertEqual(
                        self.target.read_text(encoding="utf-8").splitlines().count(op),
                        1,
                    )
                self.assertIsNotNone(server.returncode)
        self.assertEqual(
            self.calls.read_text(encoding="utf-8").splitlines(), ["save"] * 4
        )

    async def test_cancelled_write_reaps_owned_process(self):
        self.mode.write_text("timeout", encoding="utf-8")
        async with self.server() as server:
            _, save = await server.tools()
            session = Agent(OneCall(save.spec.name), [save]).session()
            pending = await session.run("save")
            request = asyncio.create_task(session.resume({pending.waiting[0].id: True}))

            async def dispatched():
                while not self.target.exists():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(dispatched(), 2)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertIsNotNone(session.uncertain)
            self.assertEqual(
                self.calls.read_text(encoding="utf-8").splitlines(), ["save"]
            )
        self.assertIsNotNone(server.returncode)

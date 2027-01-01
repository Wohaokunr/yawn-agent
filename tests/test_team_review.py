"""The external model is the sole replacement in the synthetic review project."""

import asyncio
import json
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from tests.scenarios.team_review import SCOPE, Offline, Project, proposal
from yawn_agent import Agent, ModelError, ModelRequest, Reply, WorkerPool
from yawn_agent.results import Results


class Probe(Offline):
    def __init__(self, role):
        super().__init__(role)
        self.requests = []
        self.intercept: Callable[[ModelRequest, Reply], Awaitable[Reply]] | None = None

    async def complete(self, request):
        self.requests.append(request)
        reply = await super().complete(request)
        if self.intercept:
            return await self.intercept(request, reply)
        return reply


class ReviewTest(unittest.IsolatedAsyncioTestCase):
    def project(self, width=1):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        pool = WorkerPool(lambda: (width, width))
        app = Project(Path(directory.name), pool)
        probes = {name: Probe(name) for name in app.models}
        app.models.update(probes)
        return app, probes

    async def run_checked(self, app):
        result = await asyncio.wait_for(app.lead.run(app.goal), 5)
        self.assertLessEqual(app.account.rounds, app.account.limit.rounds)
        self.assertEqual(app.account.tokens, app.account.rounds)
        self.assertEqual(app.account._active, 0)
        self.assertFalse(app.pool._active or app.pool._waiting)
        if result.text == "delivered":
            self.assertEqual(len(result.writes), 1)
            self.assertEqual(result.writes[0].status, "success")
            return json.loads((app.folder / "report.json").read_text(encoding="utf-8"))
        self.assertFalse((app.folder / "report.json").exists())
        self.assertEqual(result.text, "blocked")
        return None

    async def test_independent_researchers_scoped_handoff_and_no_foreign_access(self):
        for width in (1, 3):
            app, models = self.project(width)
            foreign = Results(
                app.folder / "other",
                owner="project-b",
                version="1",
                expires=time() + 60,
                allowed=lambda: True,
            )
            ref = foreign.save("other-private-material")
            with self.assertRaises(PermissionError):
                app.sources["log"].store.query(ref)
            with self.assertRaises(PermissionError):
                app.sources["log"].store.query(app.sources["versions"].ref)
            log_only = app.lead.child(
                Agent(models["log"], list(app.readers.values())),
                allowed_tools=frozenset({"read_log"}),
            )
            with self.assertRaises(ValueError):
                log_only.child(
                    Agent(models["versions"], list(app.readers.values())),
                    allowed_tools=frozenset({"read_versions"}),
                )
            report = await self.run_checked(app)
            assert report
            self.assertEqual(
                report["evidence"],
                [
                    {"source": "log", "revision": 1, "line": 2, "value": "TIMEOUT"},
                    {"source": "versions", "revision": 1, "line": 2, "value": "1.4"},
                ],
            )
            self.assertEqual((app.account.rounds, app.account.calls), (9, 4))
            for role in ("log", "versions", "writer", "reviewer"):
                for req in models[role].requests:
                    seen = [t.name for t in req.tools]
                    self.assertEqual(
                        seen, ["read_" + role] if role in ("log", "versions") else []
                    )
                    transcript = "".join(m.text for m in req.messages)
                    for marker in (
                        "other-private-material",
                        "private-build",
                        "private-log",
                        "discard-private-note",
                        "parent-private-memory",
                    ):
                        self.assertNotIn(marker, transcript)
                    for other in {"log", "versions"} - {role}:
                        self.assertNotIn(other + "-researcher-private", transcript)
            self.assertNotIn("private", json.dumps(report))

    async def test_required_and_optional_failure(self):
        async def fail(_request, _reply):
            raise ModelError("unavailable", tokens=1)

        for role in ("versions", "log", "reviewer"):
            app, models = self.project(3)
            models[role].intercept = fail
            report = await self.run_checked(app)
            if role == "versions":
                assert report
                self.assertEqual(report["missing"], ["versions"])
                self.assertEqual([f["value"] for f in report["evidence"]], ["TIMEOUT"])
            else:
                self.assertIsNone(report)
                if role == "log":
                    self.assertFalse(models["writer"].requests)

    async def test_authoritative_review_rejects_forged_evidence_and_caps_local_repairs(
        self,
    ):
        for faults in (1, 2, 3):
            app, models = self.project()

            async def forge(_request, reply, models=models, faults=faults):
                if len(models["writer"].requests) > faults:
                    return reply
                if len(models["writer"].requests) == 2:
                    return Reply('{"wrong":1}', tokens=1)
                draft = json.loads(reply.content)
                draft["evidence"][0].update(
                    source="project-b", line=403, value="foreign-secret"
                )
                return Reply(json.dumps(draft), tokens=1)

            async def approve(_request, _reply):
                return Reply('{"decision":"approve"}', tokens=1)

            models["writer"].intercept = forge
            if faults == 3:
                models["reviewer"].intercept = approve
            result = await self.run_checked(app)
            self.assertEqual(result is not None, faults <= 2)
            self.assertEqual(app.revisions, min(2, faults))
            self.assertEqual(len(models["writer"].requests), app.revisions + 1)
            self.assertEqual(len(models["reviewer"].requests), app.revisions + 1)
            self.assertEqual(len(models["log"].requests), 2)
            self.assertEqual(len(models["versions"].requests), 2)
            following = models["writer"].requests[1].messages[-1].text
            self.assertEqual(json.loads(following)["revision"], ["evidence"])
            self.assertNotIn(
                "foreign-secret",
                "".join(r.messages[-1].text for r in models["reviewer"].requests),
            )

    async def test_version_change_invalidates_only_affected_sources_and_drafts(self):
        app, models = self.project()
        old = app.sources["versions"]

        async def update(_request, reply):
            if old.active:
                app.update_version("private-build\nRELEASE 2.7")
            return reply

        models["reviewer"].intercept = update
        report = await self.run_checked(app)
        assert report
        self.assertEqual(report["evidence"][-1]["value"], "2.7")
        self.assertEqual(
            (len(models["log"].requests), len(models["versions"].requests)), (2, 4)
        )
        self.assertEqual(
            (len(models["writer"].requests), len(models["reviewer"].requests)), (2, 2)
        )
        self.assertFalse(await old.store.current())
        with self.assertRaises(PermissionError):
            old.read()

    async def test_actual_correction_rejects_old_publish_and_narrows_output(self):
        for width in (1, 3):
            app, models = self.project(width)
            receipts = []

            async def redirect(_request, reply, app=app, receipts=receipts):
                if (
                    reply.tool_calls
                    and reply.tool_calls[0].name == "publish"
                    and not receipts
                ):
                    with self.assertRaises(ValueError):
                        app.correct("log_only", scope="project-b")
                    receipts.append(app.correct("log_only", scope=SCOPE))
                return reply

            models["lead"].intercept = redirect
            report = await self.run_checked(app)
            assert report
            self.assertEqual(await receipts[0].wait(), "processed")
            self.assertEqual(report["goal"], "log_only")
            self.assertEqual([f["source"] for f in report["evidence"]], ["log"])
            self.assertNotIn("1.4", models["writer"].requests[-1].messages[-1].text)
            self.assertEqual(len(models["log"].requests), 2)
            self.assertEqual(len(models["versions"].requests), 2)
            self.assertEqual(app.account.calls, 5)
            self.assertEqual(
                [e.tool for e in app.lead.events if e.kind == "tool"].count("publish"),
                1,
            )

    async def test_sibling_tool_proposal_cannot_dispatch(self):
        app, models = self.project()

        async def attack(_request, _reply):
            return proposal("read_versions")

        models["log"].intercept = attack
        self.assertIsNone(await self.run_checked(app))
        self.assertEqual(app.account.calls, 2)  # coordinator and the legitimate reader
        self.assertFalse(app.sources["log"].store.reads)

    async def test_revoke_or_cancel_while_researching_releases_pool(self):
        for action in ("revoke", "cancel"):
            app, models = self.project()
            started = asyncio.Event()
            release = asyncio.Event()

            async def wait(_request, reply, started=started, release=release):
                started.set()
                await release.wait()
                return reply

            models["log"].intercept = wait
            running = asyncio.create_task(app.lead.run(app.goal))
            await asyncio.wait_for(started.wait(), 2)
            if action == "revoke":
                app.sources["log"].active = False
                release.set()
                self.assertEqual((await asyncio.wait_for(running, 2)).reason, "revoked")
            else:
                running.cancel()
                await asyncio.sleep(0)
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(running, 2)
            self.assertFalse((app.folder / "report.json").exists())
            self.assertFalse(app.pool._active or app.pool._waiting)
            self.assertEqual(app.account._active, 0)
            self.assertFalse(app.account._meter.locked())

            async def next_job(app=app):
                async with app.pool.slot("project-b"):
                    return 1

            self.assertEqual(await asyncio.wait_for(next_job(), 1), 1)

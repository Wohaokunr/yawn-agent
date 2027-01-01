"""Exercise execution boundaries through the public session and team APIs."""

import asyncio
from time import perf_counter
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from yawn_agent import (
    Agent,
    Budget,
    Checkpoint,
    Reply,
    SessionGroup,
    SharedBudget,
    ToolCall,
    ToolLimits,
    ToolOutput,
    Wait,
    WorkerPool,
    tool,
)


def propose(*names):
    return Reply(
        tool_calls=tuple(ToolCall(str(i), n, "{}") for i, n in enumerate(names))
    )


def reload_checkpoint(session):
    data = session.checkpoint.dumps(lambda _: True)
    session.checkpoint = Checkpoint.load(data, lambda *_: True)


@tool(version="1")
def read():
    return "data"


class ExecutionBoundaries(IsolatedAsyncioTestCase):
    async def test_falsey_hooks_still_confirm_persist_and_project(self):
        for source in ("confirm", "review"):
            with self.subTest(source=source):
                policy = MagicMock(return_value=Wait("confirm", "Save?", "v1"))
                persist = MagicMock(return_value=None)
                project = MagicMock(return_value="masked")
                for hook in (policy, persist, project):
                    hook.__bool__.return_value = False

                @tool(
                    writes=source == "review",
                    confirm=policy if source == "confirm" else None,
                )
                def save():
                    return "raw"

                model = AsyncMock()
                model.complete.side_effect = [propose("save"), Reply("done")]
                session = Agent(model, [save], project=project).session(
                    review=policy if source == "review" else None, persist=persist
                )
                first = await session.run("go")
                self.assertTrue(save.writes)
                self.assertEqual((first.reason, first.dispatched), ("waiting", 0))
                (pending,) = first.waiting
                self.assertTrue((await session.resume({pending.id: True})).completed)
                states = [c.args[0] for c in persist.call_args_list]
                self.assertEqual(
                    [s.writes[-1].status for s in states if s.writes],
                    ["unknown", "success"],
                )
                self.assertEqual(
                    model.complete.await_args.args[0].messages[-1].text, "masked"
                )

    async def test_cancelled_owner_rejects_late_tool_proposal(self):
        for owner in ("stream", "collect"):
            with self.subTest(owner=owner):
                await self.cancel_owner(owner)

    async def cancel_owner(self, owner):
        entered, effects = asyncio.Event(), []

        @tool(writes=True)
        def save():
            effects.append("save")

        async def complete(_):
            if entered.is_set():
                return Reply("late")
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return propose("save")

        model = AsyncMock()
        model.complete.side_effect = complete
        session = Agent(model, [save]).session()
        if owner == "stream":
            async with session.turn().stream("go"):
                await asyncio.wait_for(entered.wait(), 2)
        else:
            queued = AsyncMock()
            queued.complete.return_value = Reply("unexpected")
            team = SessionGroup(
                {"a": session, "b": Agent(queued).session()},
                pool=WorkerPool(lambda: (1, 1)),
            )
            task = asyncio.create_task(
                team.collect({"a": "go", "b": "later"}, on_result=lambda *_: True)
            )
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            queued.complete.assert_not_awaited()
        self.assertFalse(effects or session.messages)
        model.complete.assert_awaited_once()

    async def test_revoked_or_unreconciled_parent_cannot_delegate(self):
        @tool(writes=True)
        def save():
            return ToolOutput("verify", status="unknown")

        for revoked in (True, False):
            with self.subTest(revoked=revoked):
                model = AsyncMock()
                model.complete.side_effect = [
                    Reply("accepted") if revoked else propose("save"),
                    propose("save"),
                ]
                agent = Agent(model, [save])
                session = agent.session(shared=SharedBudget(Budget()))
                await session.run("first")
                if revoked:
                    SessionGroup({"a": session}).leave("a")
                else:
                    self.assertEqual(session.recovery, "reconcile")
                try:
                    child = session.turn().child(agent, allowed_tools={"save"})
                except ValueError:
                    pass
                else:
                    self.assertEqual((await child.run("again")).reason, "revoked")
                model.complete.assert_awaited_once()

    async def test_approval_keeps_original_index_after_read_prefix(self):
        @tool(
            version="1",
            confirm=lambda i: Wait("confirm", f"Save #{i.index + 1}?", "v1"),
        )
        def save():
            return "saved"

        model = AsyncMock()
        model.complete.side_effect = [propose("read", "save"), Reply("done")]
        session = Agent(model, [read, save]).session()
        (p,) = (await session.run("go")).waiting
        self.assertEqual(p.wait.prompt, "Save #2?")
        reload_checkpoint(session)
        result = await session.resume({p.id: True})
        self.assertEqual((result.reason, result.dispatched), ("stop", 2))

    async def test_verified_write_keeps_original_number_after_second_pause(self):
        @tool(
            version="1", confirm=lambda i: Wait("confirm", "Save?", f"ref:{i.number}")
        )
        def save():
            return "saved"

        def observe(event):
            if event.kind == "tool_done" and event.call_id == "0":
                run.steer(kind="pause")

        model = AsyncMock()
        model.complete.side_effect = [propose("save", "save"), Reply("done")]
        session = Agent(model, [save]).session(on_event=observe)
        a, b = (await session.run("go")).waiting
        reload_checkpoint(session)
        run = session.turn()
        paused = await run.resume({a.id: True, b.id: True})
        self.assertEqual((paused.reason, paused.dispatched), ("paused", 1))
        reload_checkpoint(session)
        result = await session.resume()
        self.assertEqual((result.reason, result.dispatched), ("stop", 2))
        self.assertEqual([w.reference for w in result.writes], ["ref:1", "ref:2"])

    async def test_shared_zero_batch_hides_tools_before_inference(self):
        shared = SharedBudget(Budget(batch=ToolLimits(calls=0)))
        model = AsyncMock()
        model.complete.return_value = Reply("done")
        await Agent(model, [read]).session(shared=shared).run("go")
        self.assertEqual(model.complete.await_args.args[0].tools, ())

    async def test_current_precedes_permission_for_recovered_read(self):
        @tool(confirm=lambda _: Wait("confirm", "Save?", "v1"))
        def save():
            self.fail("revoked")

        model = AsyncMock()
        model.complete.return_value = propose("read", "save")
        current = AsyncMock(return_value=True)
        permit = AsyncMock(return_value=True)
        session = Agent(model, [read, save]).session(current=current, permit=permit)
        (p,) = (await session.run("go")).waiting
        current.reset_mock()
        permit.reset_mock()
        current.return_value = False
        self.assertEqual((await session.resume({p.id: True})).reason, "revoked")
        current.assert_awaited()
        permit.assert_not_awaited()
        model.complete.assert_awaited_once()

    async def test_each_pause_counts_time_in_persistence(self):
        now = perf_counter()

        def persist(state):
            nonlocal now
            now += 3

        def observe(event):
            if event.kind in ("start", "resumed"):
                run.steer(kind="pause")

        model = AsyncMock()
        session = Agent(model, budget=Budget(seconds=5)).session(
            persist=persist, on_event=observe
        )
        with patch("yawn_agent.agent.perf_counter", lambda: now):
            run = session.turn()
            self.assertEqual((await run.run("go")).reason, "paused")
            run = session.turn()
            with self.assertRaises(asyncio.TimeoutError):
                await run.resume()
        model.complete.assert_not_awaited()

    async def test_correction_resets_local_consent_but_retains_external_result(self):
        effects = []

        @tool(writes=True, version="1")
        def save():
            effects.append("local")

        @tool(writes=True, version="1")
        def remote():
            self.fail("already executed by host")

        def observe(event):
            if event.kind == "resumed" and not receipts:
                receipts.append(run.steer("change", kind="correct"))

        def review(item):
            kind = "confirm" if item.call.name == "save" else "external"
            return Wait(kind, "apply?", "v1")

        receipts = []
        model = AsyncMock()
        model.complete.side_effect = [propose("save", "remote"), Reply("done")]
        session = Agent(model, [save, remote]).session(on_event=observe, review=review)
        local, external = (await session.run("go")).waiting
        run = session.turn()
        result = await run.resume({local.id: True, external.id: "saved"})
        self.assertEqual((result.reason, receipts[0].status), ("paused", "unconsumed"))
        reload_checkpoint(session)
        (fresh,) = (await session.resume()).waiting
        self.assertNotEqual(fresh.id, local.id)
        result = await session.resume({fresh.id: False})
        self.assertEqual((result.reason, effects), ("stop", []))
        self.assertEqual([w.id for w in result.writes], [external.id])

    async def test_correction_during_save_retires_published_consent(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                await self.correct_during_save(fail)

    async def correct_during_save(self, fail):
        effects, stored, corrections, ends = [], [], [], []

        @tool(version="1", confirm=lambda _: Wait("confirm", "save?", "1"))
        def save():
            effects.append("saved")

        def observe(event):
            if event.kind == "end":
                ends.append(event.status)
            if event.kind == "resumed" and not corrections:
                run.steer(kind="pause")

        def persist(state):
            stored.append(state)
            if fail and len(stored) == 3:
                raise OSError("replacement not confirmed")
            if any(p.answer is True for p in state.waiting):
                corrections.append(run.steer("change", kind="correct"))

        model = AsyncMock()
        model.complete.side_effect = [propose("save"), Reply("done")]
        session = Agent(model, [save]).session(on_event=observe, persist=persist)
        (first,) = (await session.run("go")).waiting
        run = session.turn()
        if fail:
            with self.assertRaises(OSError):
                await run.resume({first.id: True})
            self.assertEqual((run.result.reason, ends[-1]), ("failed", "failed"))
        else:
            self.assertEqual((await run.resume({first.id: True})).reason, "paused")
        last = stored[-1]
        self.assertIsNone(last.waiting[0].answer)
        self.assertNotEqual(last.id, stored[-2].id)
        with self.assertRaises(ValueError):
            stored[-2].dumps(lambda _: True)
        reload_checkpoint(session)
        result = await session.resume()
        self.assertEqual((effects, result.reason), ([], "waiting"))
        self.assertNotEqual(result.waiting[0].id, first.id)

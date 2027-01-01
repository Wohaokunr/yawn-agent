"""Interruptions at ownership, authorization, settlement and replay boundaries."""

import asyncio
from contextlib import AsyncExitStack
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    Budget,
    Checkpoint,
    Reply,
    SharedBudget,
    ToolCall,
    ToolLimits,
    Wait,
    tool,
)


class ResumeInterruptions(IsolatedAsyncioTestCase):
    async def test_context_abort_after_admission_releases_session_and_input(self):
        async def context(step):
            raise OSError("source unavailable")

        def observe(event):
            if event.kind == "start":
                pending.append(run.steer("extra"))

        model, pending = AsyncMock(), []
        session = Agent(model, context=context).session(on_event=observe)
        run = session.turn()
        with self.assertRaises(OSError):
            await run.run("go")
        self.assertEqual(
            (run.result.rounds, run.result.calls, session.recovery), (0, 0, "none")
        )
        self.assertEqual(await pending[0].wait(), "unconsumed")
        self.assertFalse(session.messages)
        model.complete.assert_not_awaited()

    async def test_host_replay_abort_keeps_cost_and_never_commits_or_publishes_evidence(
        self,
    ):
        from yawn_agent import AgentRun, RunPlan, ToolOutput

        model = AsyncMock(
            return_value=Reply(
                tool_calls=(ToolCall("x", "read", "{}"),), tokens=7, attempts=2
            )
        )
        execute = AsyncMock(return_value=ToolOutput("evidence"))
        replay = AsyncMock(side_effect=OSError("storage unavailable"))
        run = AgentRun(
            RunPlan(
                complete=model, preflight=lambda _: True, execute=execute, replay=replay
            )
        )
        with self.assertRaises(OSError):
            await run.run()
        self.assertEqual(
            (
                run.result.reason,
                run.result.phase,
                run.result.tokens,
                run.result.attempts,
            ),
            ("failed", "replay", 7, 2),
        )
        self.assertFalse(
            run.result.committed or run.session.messages or run.settled_tools
        )
        self.assertEqual(run.session.recovery, "none")
        self.assertEqual(
            (execute.await_count, replay.await_count, model.await_count), (1, 1, 1)
        )

    async def test_protected_read_binding_cannot_disappear_during_recovery(self):
        @tool(version="1")
        def read():
            return "private"

        @tool(version="1", writes=True)
        def save():
            self.fail()

        model = AsyncMock()
        calls = tuple(ToolCall(n, n, "{}") for n in ("read", "save"))
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]

        def review(item):
            return Wait("confirm", "save?", "1") if item.call.name == "save" else None

        session = Agent(model, [read, save]).session(review=review)
        (pending,) = (await session.run("go")).waiting
        cp = Checkpoint.load(session.checkpoint.dumps(lambda _: True), lambda *_: True)
        without_read = Agent(model, [save]).session(checkpoint=cp, review=review)
        with self.assertRaisesRegex(ValueError, "binding"):
            await without_read.resume({pending.id: False})
        self.assertFalse(cp._spent)
        self.assertEqual(model.complete.await_count, 1)

    async def test_prewrite_failure_keeps_local_negative_receipt_with_same_id(self):
        @tool(writes=True)
        def save():
            self.fail()

        model, intents = AsyncMock(), []
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "save", "{}"),)),
            Reply("done"),
        ]

        def persist(cp):
            if cp.writes:
                intents.append(cp.writes[0])
                raise OSError("store")

        session = Agent(model, [save]).session(
            review=lambda _: Wait("confirm", "save?", "1"), persist=persist
        )
        (p,) = (await session.run("go")).waiting
        with self.assertRaises(OSError):
            await session.resume({p.id: True})
        (receipt,) = session.checkpoint.writes
        self.assertEqual(
            (receipt.status, receipt.dispatched, receipt.id),
            ("not_executed", False, intents[0].id),
        )
        self.assertEqual(session.checkpoint.history[-1].text, "Write not executed.")
        self.assertEqual((await session.resume(inference_only=True)).dispatched, 0)

    async def test_pause_keeps_admitted_batch_across_multiple_resumes(self):
        effects = []

        @tool
        def read():
            effects.append("read")
            return "evidence"

        @tool(writes=True)
        def save():
            effects.append("save")

        model = AsyncMock()
        calls = tuple(ToolCall(n, n, "{}") for n in ("read", "save"))
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]

        def observe(event):
            if event.kind == trigger:
                run.steer(kind="pause")

        session = Agent(model, [read, save]).session(on_event=observe)
        for trigger in ("tool_done", "permission", "tool"):
            run = session.turn()
            paused = await (run.run("go") if not effects else run.resume())
            self.assertEqual(
                (paused.reason, paused.calls, paused.dispatched), ("paused", 1, 1)
            )
            self.assertEqual(session.checkpoint.operations, calls[1:])
            self.assertEqual(session.checkpoint.history[-1].text, "evidence")
        trigger = ""
        self.assertEqual((await session.resume()).reason, "stop")
        self.assertEqual(effects, ["read", "save"])

    async def test_parallel_pause_before_first_slot_only_resumes_unstarted_read(self):
        effects = []

        @tool(parallel_safe=True, thread_limit=1)
        def read():
            effects.append("read")

        @tool(parallel_safe=True)
        async def fast():
            effects.append("fast")
            run.steer(kind="pause")
            await held.aclose()

        calls = tuple(ToolCall(n, n, "{}") for n in ("read", "fast"))
        model = AsyncMock()
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]
        session = Agent(
            model, [read, fast], Budget(batch=ToolLimits(parallel=2))
        ).session()
        run = session.turn()
        held = AsyncExitStack()
        await held.enter_async_context(read._slots.slot("read"))
        result = await run.run("go")
        self.assertEqual(
            (result.calls, result.dispatched, result.reason), (1, 1, "paused")
        )
        self.assertEqual(session.checkpoint.operations, calls[:1])
        self.assertEqual((await session.resume()).calls, 2)
        self.assertEqual(effects, ["fast", "read"])

    async def test_noncontiguous_dispatch_keeps_the_queued_read(self):
        effects = []

        @tool(writes=True, version="1")
        def save():
            effects.append("save")

        @tool(version="1", parallel_safe=True, thread_limit=1)
        def blocked():
            effects.append("blocked")

        @tool(version="1", parallel_safe=True)
        async def fails():
            effects.append("fails")
            raise OSError

        model = AsyncMock()
        calls = tuple(ToolCall(n, n, "{}") for n in ("save", "blocked", "fails"))
        model.complete.side_effect = [Reply(tool_calls=calls), Reply("done")]
        session = Agent(
            model, [save, blocked, fails], Budget(batch=ToolLimits(parallel=2))
        ).session()
        assert blocked._slots
        async with blocked._slots.slot("blocked"):
            with self.assertRaises(OSError):
                await session.run("go")
        assert session.checkpoint
        cp = Checkpoint.load(session.checkpoint.dumps(lambda _: True), lambda *_: True)
        self.assertEqual((cp.calls, cp.dispatched, cp.operations), (2, 2, (calls[1],)))
        self.assertEqual((await session.resume()).calls, 3)
        self.assertEqual(effects, ["save", "fails", "blocked"])

    async def test_interrupted_answer_is_recoverable_before_any_new_dispatch(self):
        for kind, answer in (("external", "saved"), ("confirm", True), ("ask", "info")):
            for fault in ("pause", "timeout", "cancel", "permission", "preflight"):
                with self.subTest(kind=kind, fault=fault):
                    await self.interrupt(kind, answer, fault)

    async def interrupt(self, kind, answer, fault):
        model, effects, stored = AsyncMock(), [], []
        model.complete.side_effect = [
            Reply(
                tool_calls=(ToolCall("proposal", "write", "{}"),), tokens=3, attempts=1
            ),
            Reply("done", tokens=2, attempts=1),
        ]

        def write():
            effects.append(1)
            return "saved"

        armed = False

        def observe(event):
            nonlocal armed
            if event.kind == "resumed":
                armed = True
                if fault == "pause":
                    run.steer(kind="pause", scope="x")
            if event.kind == "validated" and armed and fault == "preflight":
                run.steer(kind="pause", scope="x")

        async def current():
            if armed and fault == "timeout":
                raise asyncio.TimeoutError
            if armed and fault == "cancel":
                raise asyncio.CancelledError
            return True

        async def permit(call):
            if armed and fault == "permission":
                raise OSError("offline")
            return True

        account = SharedBudget(Budget(tool_calls=1, tokens=5))
        agent = Agent(model, [tool(write, writes=True, version="1")])
        session = agent.session(
            scope="x",
            review=lambda _: Wait(kind, "result", "1"),
            on_event=observe,
            permit=permit,
            current=current,
            shared=account,
            persist=stored.append,
        )
        first = await session.run("save")
        original = session.checkpoint
        (pending,) = first.waiting
        run = session.turn()
        errors = {
            "timeout": asyncio.TimeoutError,
            "cancel": asyncio.CancelledError,
            "permission": OSError,
        }
        if fault in errors:
            with self.assertRaises(errors[fault]):
                await run.resume({pending.id: answer})
        else:
            self.assertEqual((await run.resume({pending.id: answer})).reason, "paused")
        self.assertEqual(
            (effects, model.complete.await_count, session.messages), ([], 1, [])
        )
        state = session.checkpoint
        assert state and original
        self.assertTrue(original._spent)
        self.assertNotEqual(state.id, original.id)
        self.assertEqual(stored[-1], state)
        self.assertEqual(
            (state.operations, state.waiting),
            ((pending.call,), (pending.respond(answer),)),
        )
        self.assertEqual((state.rounds, state.tokens, state.dispatched), (1, 3, 0))
        with self.assertRaises(ValueError):
            await session.resume({pending.id: answer})
        session.checkpoint = Checkpoint.load(
            state.dumps(lambda _: True), lambda *_: True
        )
        fault = ""
        result = await session.resume()
        self.assertEqual(
            (
                result.task_id,
                result.calls,
                result.rounds,
                result.tokens,
                result.attempts,
            ),
            (first.task_id, 1, 2, 5, 2),
        )
        self.assertEqual((account.calls, account.tokens), (int(kind != "ask"), 5))
        self.assertEqual(effects, [1] if kind == "confirm" else [])
        self.assertEqual(len(result.writes), int(kind != "ask"))
        if kind == "external":
            self.assertEqual(result.writes[0].id, pending.id)
        self.assertEqual(
            model.complete.await_args.args[0].messages[-1].text,
            "info" if kind == "ask" else "saved",
        )

    async def test_revoked_after_external_result_keeps_only_operation_identity(self):
        for action in ("clear", "revoke", "deny", "revision"):
            await self.revoke(action)

    async def revoke(self, action):
        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("p", "write", "{}"),))

        def write():
            self.fail("must not repeat")

        def observe(event):
            if event.kind == "resumed":
                if action == "clear":
                    session.clear()
                elif action == "revoke":
                    run.steer(kind="revoke")

        revision = "original"
        permit = AsyncMock(return_value=True)
        session = Agent(model, [tool(write, writes=True)]).session(
            on_event=observe,
            permit=permit,
            review=lambda _: Wait("external", "result", revision),
        )
        (p,) = (await session.run("private")).waiting
        if action == "revision":
            revision = "changed"
        permit.return_value = action != "deny"
        run = session.turn()
        result = await run.resume({p.id: "private material"})
        self.assertEqual((result.reason, result.writes), ("revoked", ()))
        state = session.checkpoint
        assert state and state.reconciliation_only
        self.assertEqual([(w.id, w.status) for w in state.writes], [(p.id, "success")])
        self.assertNotIn("private", state.dumps(lambda _: True))
        self.assertFalse(session.messages or state.history or state.operations)
        model.complete.assert_awaited_once()

    async def test_interrupted_projection_requests_result_by_id_without_storing_raw_text(
        self,
    ):
        model, stored = AsyncMock(), []
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "write", "{}"),)),
            Reply("ok"),
        ]

        def write():
            self.fail("external operation must not run locally")

        def observe(event):
            if event.kind == "resumed" and not run.result:
                run.steer(kind="pause")

        agent = Agent(
            model,
            [tool(write, writes=True, version="1")],
            project=lambda i, r: "projected",
        )
        session = agent.session(
            on_event=observe,
            review=lambda _: Wait("external", "result", "v1"),
            persist=stored.append,
        )
        (p,) = (await session.run("go")).waiting
        run = session.turn()
        await run.resume({p.id: "protected"})
        body = stored[-1].dumps(lambda _: True)
        self.assertNotIn('"protected"', body)
        session.checkpoint = Checkpoint.load(body, lambda *_: True)
        self.assertTrue(session.checkpoint.waiting[0].redeliver)
        self.assertEqual(session.recovery, "redeliver")
        for invalid in ({}, {p.id: False}):
            with self.assertRaisesRegex(ValueError, "Resubmit"):
                await session.resume(invalid)
        result = await session.resume({p.id: "protected"})
        self.assertEqual(result.writes[0].id, p.id)
        self.assertEqual(session.messages[-2].text, "projected")
        self.assertFalse(any(x.dispatched for x in stored))

    async def test_failed_pause_save_is_local_and_ownership_is_released(self):
        model = AsyncMock()
        model.complete.return_value = Reply("ok")

        def observe(event):
            if event.kind == "start":
                run.steer(kind="pause")

        def fail(state):
            raise OSError("store")

        session = Agent(model).session(on_event=observe, persist=fail)
        run = session.turn()
        with self.assertRaises(OSError):
            await run.run("keep")
        self.assertEqual(run.result.phase, "persist")
        self.assertEqual(session.checkpoint.history[0].text, "keep")
        self.assertEqual((await session.resume()).text, "ok")
        model.complete.assert_awaited_once()

    async def test_pause_before_external_handoff_does_not_forge_a_paid_slot(self):
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "write", "{}"),)),
            Reply("ok"),
        ]
        account = SharedBudget(Budget(tool_calls=1))

        def write():
            self.fail()

        def review(_):
            if not run.result:
                run.steer(kind="pause")
            return Wait("external", "result", "1")

        session = Agent(model, [tool(write, writes=True)]).session(
            shared=account, review=review
        )
        run = session.turn()
        self.assertEqual((await run.run("go")).reason, "paused")
        self.assertFalse(session.checkpoint.waiting or account.calls)
        (p,) = (await session.resume()).waiting
        self.assertEqual(account.calls, 1)
        await session.resume({p.id: "saved"})
        self.assertEqual(account.calls, 1)

    async def test_leave_with_prior_unknown_and_answered_later_external(self):
        from yawn_agent import SessionGroup, ToolOutput

        model = AsyncMock()
        model.complete.return_value = Reply(
            tool_calls=tuple(ToolCall(k, "write", "{}") for k in "ab")
        )

        def write():
            return ToolOutput("verify", status="interrupted")

        def review(i):
            return Wait(
                "confirm" if i.call.id == "a" else "external", "result", i.call.id
            )

        session = Agent(model, [tool(write, writes=True)]).session(review=review)
        team = SessionGroup({"member": session})
        a, b = (await session.run("go")).waiting
        result = await session.resume({a.id: True, b.id: "private"})
        operation = result.writes[-1].id
        team.leave("member")
        body = session.checkpoint.dumps(lambda _: True)
        self.assertNotIn("private", body)
        session.checkpoint = Checkpoint.load(body, lambda *_: True)
        self.assertEqual(session.uncertain.id, operation)
        self.assertEqual(session.recovery, "reconcile")
        self.assertEqual(session.checkpoint.writes[0].id, b.id)
        session.reconcile(operation, outcome="success")
        self.assertIsNone(session.uncertain)

    async def test_external_output_precedes_next_authorization_await(self):
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "write", "{}"),)),
            Reply("done"),
        ]

        def write():
            self.fail()

        timeout = False

        def observe(event):
            nonlocal timeout
            timeout = event.kind == "tool_done"

        async def current():
            if timeout:
                raise asyncio.TimeoutError
            return True

        session = Agent(model, [tool(write, writes=True)]).session(
            current=current,
            on_event=observe,
            review=lambda _: Wait("external", "result", "1"),
        )
        (p,) = (await session.run("go")).waiting
        with self.assertRaises(asyncio.TimeoutError):
            await session.resume({p.id: "evidence"})
        self.assertEqual(session.checkpoint.history[-1].text, "evidence")
        self.assertFalse(session.checkpoint.waiting or session.checkpoint.operations)
        self.assertEqual((await session.resume()).reason, "stop")
        self.assertEqual(
            model.complete.await_args.args[0].messages[-1].text, "evidence"
        )

    async def test_checkpointed_input_is_not_a_redelivery_request(self):
        receipts = []
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "write", "{}"),)),
            asyncio.TimeoutError,
            Reply("done"),
        ]

        def write():
            receipts.append(run.steer("new instruction"))
            return "ok"

        session = Agent(model, [tool(write, writes=True)]).session()
        run = session.turn()
        with self.assertRaises(asyncio.TimeoutError):
            await run.run("go")
        self.assertEqual(await receipts[0].wait(), "checkpointed")
        await session.resume()
        self.assertEqual([m.text for m in session.messages].count("new instruction"), 1)

    async def test_cleanup_persistence_failure_still_emits_terminal_and_releases_owner(
        self,
    ):
        events = []
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "write", "{}"),)),
            asyncio.CancelledError,
        ]

        def write():
            return "done"

        def persist(state):
            if state.rounds == 2:
                raise OSError("disk")

        session = Agent(model, [tool(write, writes=True)]).session(
            persist=persist, on_event=events.append
        )
        with self.assertRaises(asyncio.CancelledError) as cancelled:
            await session.run("go")
        self.assertIsInstance(cancelled.exception.__cause__, OSError)
        self.assertEqual([e.kind for e in events[-2:]], ["persist_failed", "end"])
        self.assertIsNone(session._running)
        self.assertEqual(session.checkpoint.writes[0].status, "success")

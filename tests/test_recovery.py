import asyncio
import json
import unittest
from time import perf_counter
from unittest.mock import AsyncMock, Mock

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Checkpoint,
    ModelError,
    Reply,
    SessionState,
    ToolCall,
    ToolOutput,
    Wait,
    tool,
)


def write(identifier="save"):
    return Reply(tool_calls=(ToolCall(identifier, "save", "{}"),), tokens=2)


class Offline:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        result = next(self.replies)
        if isinstance(result, BaseException):
            raise result
        return result


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_snapshot_never_consumes_the_host_claim(self):
        def save():
            return "ok"

        def review(item):
            if item.call.id != "0":
                return Wait("confirm", "approve?", item.call.id)

        calls = tuple(ToolCall(str(i), "save", "{}") for i in range(3))
        agent = Agent(
            Offline(Reply(tool_calls=calls)), (tool(save, writes=True, version="1"),)
        )
        session = agent.session(review=review)
        first, second = (await session.run("save")).waiting
        await session.turn().resume({second.id: False})
        state = session.checkpoint
        assert state
        raw = state.dumps(lambda _: True)
        claim = Mock(return_value=True)
        for path, invalid in (
            (("calls",), -1),
            (("repairs",), -1),
            (("tokens",), True),
            (("attempts",), -1),
            (("elapsed",), float("nan")),
            (("elapsed",), float("inf")),
            (("protected_from",), -1),
            (("protected_from",), len(state.history) + 1),
            (("indices",), [1, 1]),
            (("indices",), [0]),
            (("writes", 0, "index"), -1),
            (("writes", 0, "number"), 0),
            (("writes", 0, "status"), "lost"),
            (("writes", 0, "dispatched"), False),
            (("writes", 0, "call", "id"), first.call.id),
            (("seen",), []),
            (("waiting", 0, "call", "arguments"), "{ }"),
            (("waiting", 1, "id"), first.id),
            (("waiting", 1, "answer"), "yes"),
        ):
            with self.subTest(path=path, invalid=invalid):
                row = data = json.loads(raw)
                for part in path[:-1]:
                    row = row[part]
                row[path[-1]] = invalid
                with self.assertRaises(ValueError):
                    Checkpoint.load(json.dumps(data), claim)
                claim.assert_not_called()
        self.assertEqual(Checkpoint.load(raw, claim), state)
        claim.assert_called_once_with(state.scope, state.id)

    async def test_continue_original_task_or_intentionally_repeat(self):
        writes = []

        def save():
            writes.append(1)
            return "receipt"

        model = Offline(
            write("1"),
            ModelError("offline"),
            write("3"),
            Reply("ok"),
            write("1"),
            Reply("again"),
        )
        agent = Agent(model, (tool(save, writes=True),), Budget(rounds=4, tool_calls=2))
        session = SessionState()
        first = AgentRun(agent, session)
        with self.assertRaises(ModelError):
            await first.run("save once")
        self.assertEqual((writes, session.messages), ([1], []))
        state = session.checkpoint
        assert state is not None
        self.assertEqual((state.rounds, state.calls, state.tokens), (2, 1, None))
        self.assertEqual(state.history[-1].text, "receipt")
        with self.assertRaises(RuntimeError):
            await AgentRun(agent, session).run("save once")
        restored = AgentRun(agent, session)
        answer = await restored.resume()
        self.assertEqual((answer.text, answer.rounds, answer.calls), ("ok", 4, 2))
        self.assertEqual((len(writes), len(model.requests)), (1, 4))
        self.assertEqual(answer.task_id, first.task_id)
        self.assertNotEqual(restored.run_id, first.run_id)
        self.assertEqual(answer.writes, state.writes)
        self.assertIsNone(session.checkpoint)
        repeated = await AgentRun(agent, session).run("save once")
        self.assertEqual(
            (repeated.text, len(writes), len(model.requests)), ("again", 2, 6)
        )
        self.assertNotEqual(repeated.task_id, answer.task_id)
        self.assertNotEqual(repeated.writes[0].id, answer.writes[0].id)

    async def test_projection_failure_is_success_and_inference_only_is_read_only(self):
        effects = []

        def save():
            effects.append(1)
            return "sensitive"

        def project(*args):
            raise ValueError("projection")

        model = Offline(write(), Reply("saved"))
        agent = Agent(model, (tool(save, writes=True, version="1"),), project=project)
        session = SessionState()
        with self.assertRaisesRegex(ValueError, "projection"):
            await AgentRun(agent, session).run("save")
        self.assertIsNone(session.uncertain)
        state = session.checkpoint
        assert state
        self.assertEqual((state.writes[0].status, state.calls), ("success", 1))
        self.assertNotIn("sensitive", state.dumps(lambda _: True))
        result = await AgentRun(agent, session).resume(inference_only=True)
        self.assertEqual((result.text, effects), ("saved", [1]))
        self.assertFalse(model.requests[-1].tools)
        self.assertEqual(model.requests[-1].messages[-1].call_id, "save")

    async def test_unknown_must_be_resolved_even_after_restore(self):
        attempts = []
        for applied in (True, False):
            attempts.clear()

            def save():
                attempts.append(1)
                if len(attempts) == 1:
                    raise ConnectionError
                return "ok"

            agent = Agent(
                Offline(write(), write("new"), Reply("ok")),
                (tool(save, writes=True, version="1"),),
            )
            session = SessionState()
            result = await AgentRun(agent, session).run("save")
            self.assertEqual(result.reason, "unknown")
            operation = result.writes[0]
            state = session.checkpoint
            assert state
            snapshot = state.dumps(lambda _: True)
            session = SessionState(
                checkpoint=Checkpoint.load(snapshot, lambda *_: True)
            )
            session.reconcile(operation.id, outcome="unknown")
            with self.assertRaises(RuntimeError):
                await AgentRun(agent, session).resume()
            self.assertEqual(len(attempts), 1)
            session.reconcile(
                operation.id, outcome="success" if applied else "not_executed"
            )
            with self.assertRaises(ValueError):
                session.reconcile(operation.id, outcome="success")
            result = await AgentRun(agent, session).resume()
            self.assertEqual((result.text, len(attempts)), ("ok", 1 if applied else 2))
            self.assertEqual(result.calls, 2)

    async def test_receipt_requires_live_binding_and_permission_before_inference(self):
        for changed in ("version", "permit", "clear"):

            def save():
                return "receipt"

            model = Offline(write(), ModelError("offline"))
            agent = Agent(model, (tool(save, writes=True),))
            session = SessionState()

            def run(allowed=True, revision="v1", agent=agent, session=session):
                return AgentRun(
                    agent,
                    session,
                    scope="owner",
                    permit=AsyncMock(return_value=allowed),
                    review=lambda _: Wait("confirm", "approve?", revision),
                )

            (request,) = (await run().run("save")).waiting
            with self.assertRaises(ModelError):
                await run().resume({request.id: True})
            state = session.checkpoint
            if changed == "clear":
                session.clear()
                with self.assertRaises(ValueError):
                    await run().resume()
                with self.assertRaises(ValueError):
                    await AgentRun(
                        agent,
                        SessionState(checkpoint=state),
                        scope="owner",
                        permit=AsyncMock(return_value=True),
                        review=lambda _: None,
                    ).resume()
            else:
                result = await run(
                    changed != "permit", "v2" if changed == "version" else "v1"
                ).resume()
                self.assertEqual(result.reason, "revoked")
                assert session.checkpoint
                self.assertTrue(session.checkpoint.reconciliation_only)
                self.assertFalse(session.checkpoint.history)
                session.discard()
            self.assertEqual(len(model.requests), 2)
            self.assertFalse(session.checkpoint)

    async def test_owner_change_requires_clear_and_old_run_stays_stale(self):
        model = Offline(Reply("confidential"), Reply("public"))
        agent = Agent(model)
        session = SessionState()
        await AgentRun(agent, session, scope="one").run("private")
        old = AgentRun(agent, session, scope="one")
        with self.assertRaises(ValueError):
            await AgentRun(agent, session, scope="other").run("read")
        session.clear()
        with self.assertRaises(ValueError):
            await old.run("retry")
        await AgentRun(agent, session, scope="other").run("ok")
        self.assertEqual([m.text for m in model.requests[-1].messages], ["ok"])

    async def test_revoke_after_commit_invalidates_history_and_runs(self):
        model = Offline(Reply("confidential"), Reply("public"))
        agent = Agent(model)
        session = agent.session(scope="one")
        await session.run("private")
        old = session.turn()
        revoked = await AgentRun(
            agent, session, scope="one", current=AsyncMock(return_value=False)
        ).run("go")
        self.assertEqual(revoked.reason, "revoked")
        with self.assertRaises(ValueError):
            await old.run("retry")
        with self.assertRaises(ValueError):
            await session.run("read old history")
        session.clear()
        self.assertEqual((await session.run("public")).text, "public")

    async def test_commit_error_and_unserializable_output_do_not_reissue(self):
        class Unavailable(list):
            def __setitem__(self, index, value):
                raise OSError("offline")

        calls = []

        def save():
            calls.append(1)
            return object() if len(calls) == 2 else {"ok": True}

        model = Offline(
            write(), Reply("uncommitted"), Reply("ok"), write(), Reply("verified")
        )
        agent = Agent(model, (tool(save, writes=True),))
        session = SessionState(Unavailable())
        with self.assertRaises(OSError):
            await AgentRun(agent, session).run("start")
        session.messages = []
        self.assertEqual((await AgentRun(agent, session).resume()).text, "ok")
        self.assertNotIn("uncommitted", [m.text for m in model.requests[2].messages])
        with self.assertRaisesRegex(ValueError, "serialize"):
            await AgentRun(agent, session).run("again")
        self.assertIsNone(session.uncertain)
        self.assertEqual((await AgentRun(agent, session).resume()).text, "verified")
        self.assertEqual(len(calls), 2)

    async def test_failure_uses_reported_tokens_and_never_refreshes_unknown_usage(self):
        def save():
            return "ok"

        for reported in (None, 3):
            model = Offline(
                write(), ModelError("offline", tokens=reported), Reply("ok", tokens=1)
            )
            agent = Agent(model, (tool(save, writes=True),), Budget(tokens=6, rounds=3))
            session = SessionState()
            with self.assertRaises(ModelError):
                await AgentRun(agent, session).run("save")
            answer = await AgentRun(agent, session).resume()
            if reported:
                self.assertEqual(
                    (answer.text, answer.tokens, answer.rounds), ("ok", 6, 3)
                )
                self.assertEqual(model.requests[-1].remaining_tokens, 1)
            else:
                self.assertEqual(
                    (answer.reason, len(model.requests)), ("usage_missing", 2)
                )

    async def test_failed_write_is_retryable_and_external_cancel_is_unknown(self):
        count = []
        started = asyncio.Event()

        async def save():
            count.append(1)
            if len(count) == 1:
                return ToolOutput("retry", status="failed", retryable=True)
            started.set()
            await asyncio.Event().wait()

        agent = Agent(
            Offline(write(), write("second"), Reply("verified")),
            (tool(save, writes=True),),
        )
        session = SessionState()
        waiting = asyncio.create_task(AgentRun(agent, session).run("save"))
        await started.wait()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        assert session.checkpoint
        self.assertEqual(session.checkpoint.calls, 2)
        failed, op = session.checkpoint.writes
        self.assertEqual((failed.status, failed.dispatched), ("not_executed", True))
        self.assertEqual(op.status, "unknown")
        session.reconcile(op.id, outcome="success")
        answer = await AgentRun(agent, session).resume()
        self.assertEqual((len(count), answer.text), (2, "verified"))

    async def test_clearing_or_revoking_a_dispatched_write_keeps_only_reconciliation(
        self,
    ):
        for durable in (False, True):
            for action in ("clear", "revoke"):
                await self._revoke_write(durable, action)

    async def _revoke_write(self, durable, action):
        from yawn_agent import ToolContext

        entered = asyncio.Event()
        effects, records = [], []

        async def save(secret: str, ctx: ToolContext):
            effects.append(ctx.operation_id)
            entered.set()
            await asyncio.Event().wait()

        call = ToolCall("private_call", "save", '{"secret":"private_arg"}')
        agent = Agent(
            Offline(Reply("private", (call,), tokens=2)),
            [tool(save, writes=True)],
        )
        session = agent.session(
            scope="private_owner", persist=records.append if durable else None
        )
        run = session.turn()
        job = asyncio.create_task(run.run("private_input"))
        await entered.wait()
        if action == "clear":
            session.clear()
        else:
            run.steer(kind="revoke", scope=run.scope)
        result = await job
        self.assertEqual(
            (result.reason, result.tokens, result.dispatched, result.writes),
            ("revoked", 2, 1, ()),
        )
        state = session.checkpoint
        assert state and session.uncertain
        self.assertTrue(state.reconciliation_only)
        self.assertEqual(effects, [state.writes[-1].id])
        self.assertFalse(session.messages or state.history or state.operations)
        raw = state.dumps(lambda _: True)
        self.assertNotIn("private", raw)
        self.assertNotIn('"save"', raw)
        if durable:
            self.assertEqual(records[-1].writes[-1].id, effects[0])
        recovered = agent.session(checkpoint=Checkpoint.load(raw, lambda *_: True))
        for owner in (recovered, session):
            with self.assertRaises(RuntimeError):
                await owner.run("again")
            owner.reconcile(effects[0], outcome="success")
            with self.assertRaises(ValueError):
                await owner.resume()
            owner.discard()
        self.assertEqual(len(effects), 1)

    async def test_post_write_persistence_failure_is_not_retried_or_replayed(self):
        effects, records = [], []

        def save():
            effects.append(1)
            return "confidential result"

        def persist(state):
            records.append(state)
            if state.writes[-1].status == "success":
                raise OSError("storage")

        session = Agent(
            Offline(write(), Reply("verified")), [tool(save, writes=True, version="1")]
        ).session(persist=persist)
        run = session.turn()
        with self.assertRaisesRegex(OSError, "storage"):
            await run.run("go")
        self.assertEqual((len(records), effects), (2, [1]))
        assert session.checkpoint and run.result
        self.assertEqual(
            (session.checkpoint.writes[-1].status, run.result.phase),
            ("success", "persist"),
        )
        self.assertNotIn("confidential", session.checkpoint.dumps(lambda _: True))
        self.assertEqual((await session.resume(inference_only=True)).text, "verified")
        self.assertEqual(effects, [1])

    async def test_cancellation_keeps_read_prefix_and_unexecuted_suffix_without_store(
        self,
    ):
        entered = asyncio.Event()
        effects = []

        def read():
            return "evidence"

        async def save():
            effects.append(1)
            entered.set()
            await asyncio.Event().wait()

        calls = tuple(
            ToolCall(str(i), name, "{}")
            for i, name in enumerate(("read", "save", "read"))
        )
        session = Agent(
            Offline(Reply(tool_calls=calls), Reply("done")),
            [tool(read), tool(save, writes=True)],
        ).session()
        task = asyncio.create_task(session.run("go"))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        state = session.checkpoint
        assert state
        self.assertEqual(
            (state.operations, state.history[-3].text), ((calls[2],), "evidence")
        )
        session.reconcile(state.writes[-1].id, outcome="success")
        result = await session.resume()
        self.assertEqual((result.text, result.calls, effects), ("done", 3, [1]))

    async def test_final_review_timeout_never_replays_unaccepted_answer(self):
        from dataclasses import dataclass

        from yawn_agent import Structured

        @dataclass
        class Decision:
            value: int

        done = False
        effects = []

        def save():
            effects.append(1)
            return "confirmed"

        async def current():
            if done:
                raise asyncio.TimeoutError
            return True

        def accept(value):
            nonlocal done
            done = True
            return True

        session = Agent(
            Offline(write(), Reply('{"value":42}', tokens=1)),
            [tool(save, writes=True)],
            output=Structured(Decision, validate=accept),
        ).session(current=current)
        run = session.turn()
        with self.assertRaises(asyncio.TimeoutError):
            await run.run("go")
        state = session.checkpoint
        assert state and run.result
        self.assertEqual(
            (run.result.phase, run.result.rounds, run.result.tokens),
            ("authorization", 2, 3),
        )
        self.assertEqual((effects, state.history[-1].text), ([1], "confirmed"))
        self.assertFalse(session.messages or run.result.committed)

    async def test_clear_inside_persist_cannot_reinstall_approval(self):
        def save():
            raise AssertionError("obsolete write")

        def persist(state):
            session.clear()

        session = Agent(Offline(write()), [tool(save, writes=True)]).session(
            scope="owner",
            review=lambda _: Wait("confirm", "ok?", "v1"),
            persist=persist,
        )
        self.assertEqual((await session.run("private")).reason, "revoked")
        self.assertFalse(session.messages or session.checkpoint)
        with self.assertRaises(ValueError):
            await session.resume()

    async def test_slow_approval_save_cannot_reopen_expired_grant(self):
        from unittest.mock import patch

        stored = []

        def save():
            self.fail("Expired approval executed")

        def persist(state):
            stored.append(state)
            clock.return_value += 2

        session = Agent(
            Offline(write()), [tool(save, writes=True)], budget=Budget(seconds=1)
        ).session(review=lambda _: Wait("confirm", "ok?", "v1"), persist=persist)
        with (
            patch(
                "yawn_agent.agent.perf_counter", return_value=perf_counter()
            ) as clock,
            self.assertRaises(asyncio.TimeoutError),
        ):
            await session.run("go")
        pending = session.checkpoint
        assert pending
        self.assertIs(stored[-1], pending)
        self.assertGreaterEqual(pending.elapsed, 2)
        self.assertNotEqual(stored[0].id, pending.id)
        with self.assertRaises(asyncio.TimeoutError):
            await session.resume({pending.waiting[0].id: True})

    async def test_synchronous_reviewer_cannot_dispatch_past_deadline(self):
        from unittest.mock import patch

        def save():
            self.fail("Review outlived the run")

        def review(_):
            if late:
                clock.return_value += 2
            return Wait("confirm", "ok?", "v1")

        session = Agent(
            Offline(write()), [tool(save, writes=True)], budget=Budget(seconds=1)
        ).session(review=review)
        with patch(
            "yawn_agent.agent.perf_counter", return_value=perf_counter()
        ) as clock:
            late = False
            (request,) = (await session.run("go")).waiting
            late = True
            run = session.turn()
            with self.assertRaises(asyncio.TimeoutError):
                await run.resume({request.id: True})
        assert run.result
        self.assertEqual(run.result.dispatched, 0)

    async def test_reported_token_floor_survives_missing_meter_and_resume(self):
        @tool(writes=True, version="v1")
        def save():
            return "ok"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("p", "save", "{}"),), tokens=7),
            ModelError("lost"),
            Reply("ok", tokens=3),
        ]
        session = Agent(model, [save]).session()
        run = session.turn()
        with self.assertRaises(ModelError):
            await run.run("go")
        self.assertEqual((run.result.tokens, run.result.reported_tokens), (None, 7))
        self.assertEqual(session.recovery, "resume")
        final = await session.resume()
        self.assertEqual((final.tokens, final.reported_tokens), (None, 10))
        self.assertTrue(final.completed)
        self.assertIsNone(final.cost(1, 1))
        self.assertEqual(session.recovery, "none")

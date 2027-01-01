import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from test_typed import Evidence

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Checkpoint,
    Message,
    Reply,
    SessionState,
    SharedBudget,
    Structured,
    ToolCall,
    Wait,
    tool,
)


class SessionRecovery(IsolatedAsyncioTestCase):
    async def test_rebind_pending_handoff_without_repeating_or_refunding_it(self):
        def submit():
            raise AssertionError("An external handoff must not execute locally")

        def review(_):
            return Wait("external", "result?", "v1")

        model = AsyncMock()
        model.complete.side_effect = [
            Reply("ok", tokens=1, continuation="provider-only"),
            Reply(tool_calls=(ToolCall("a", "submit", "{}"),), tokens=2),
            Reply('{"line":9}', tokens=2),
        ]
        cap = Budget(rounds=3, tokens=6, tool_calls=1)
        account = SharedBudget(cap)
        agent = Agent(model, [tool(submit, writes=True, version="v1")])
        session = agent.session(scope="A", shared=account, review=review)
        session.retain_continuations = True
        await session.run("begin")
        task = await session.run(
            "submit", output=Structured(Evidence), context=[Message("user", "one-off")]
        )
        assert session.checkpoint is not None
        record = json.dumps(
            [
                session.snapshot(),
                account.snapshot(),
                session.checkpoint.dumps(lambda _: True),
            ]
        )
        self.assertNotIn("provider-only", record)
        self.assertNotIn("one-off", record)
        saved, usage, stop = json.loads(record)
        meter = SharedBudget.restore(usage, limit=Budget(rounds=20, tokens=100))
        rebuilt = Agent(model, [tool(submit, writes=True, version="v1")])
        with self.assertRaises(ValueError):
            rebuilt.session(scope="A", shared=meter, review=review, snapshot=saved)
        checkpoint = Checkpoint.load(
            stop, lambda owner, key: owner == "A" and key == saved["pending"]
        )
        with self.assertRaises(ValueError):
            rebuilt.session(
                scope="A",
                review=review,
                shared=SharedBudget(cap),
                snapshot=saved,
                checkpoint=checkpoint,
            )
        restored = rebuilt.session(
            scope="A",
            shared=meter,
            review=review,
            snapshot=saved,
            checkpoint=checkpoint,
        )
        self.assertEqual([m.text for m in restored.messages], ["begin", "ok"])
        turn = restored.turn(
            output=Structured(Evidence), context=[Message("user", "now")]
        )
        result = await turn.resume({task.waiting[0].id: "line 9"})
        self.assertEqual((result.task_id, result.require().line), (task.task_id, 9))
        self.assertEqual(
            (meter.limit, meter.rounds, meter.tokens, meter.calls), (cap, 3, 5, 1)
        )
        self.assertEqual((await restored.run("again")).reason, "budget")
        self.assertEqual(model.complete.await_count, 3)

    async def test_tool_registration_is_diagnosed_at_export_and_before_restore(self):
        def save():
            return "saved"

        def review(_):
            return Wait("confirm", "save?", "one")

        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("c", "save", "{}"),))
        original = Agent(model, [tool(save, writes=True)])
        chat = original.session(scope="owner", review=review)
        (pending,) = (await chat.run("write")).waiting
        with self.assertWarnsRegex(UserWarning, "save.*version"):
            snapshot = chat.snapshot()
        with self.assertWarnsRegex(UserWarning, "save.*version"):
            exported = chat.checkpoint.dumps(lambda _: True)
        checkpoint = Checkpoint.load(exported, lambda *_: True)
        rebuilt = Agent(model, [tool(save, writes=True)])
        with self.assertRaisesRegex(ValueError, "save.*version"):
            rebuilt.session(
                scope="owner", snapshot=snapshot, checkpoint=checkpoint, review=review
            )
        restored = rebuilt.session(scope="owner", checkpoint=checkpoint, review=review)
        with self.assertRaisesRegex(ValueError, "save.*version"):
            await restored.resume({pending.id: True})
        self.assertFalse(checkpoint._spent)
        model.complete.assert_awaited_once()

    def test_stable_versions_still_require_matching_schema_and_writes(self):
        def save(value: str):
            return value

        def changed(value: int):
            return value

        changed.__name__ = "save"
        model = AsyncMock()
        snapshot = (
            Agent(model, [tool(save, version="1")]).session(scope="owner").snapshot()
        )
        for modified in (
            tool(save, version="2"),
            tool(save, version="1", writes=True),
            tool(changed, version="1"),
        ):
            with self.assertRaisesRegex(ValueError, "binding changed for 'save'"):
                Agent(model, [modified]).session(scope="owner", snapshot=snapshot)

    async def test_guard_cannot_be_omitted_or_outlive_revocation(self):
        model = AsyncMock()
        model.complete.return_value = Reply("private")
        agent = Agent(model)
        current = AsyncMock(return_value=True)
        session = agent.session(scope="A", current=current)
        await session.run("first")
        request = model.complete.await_args.args[0]
        self.assertFalse(await request.current())
        saved = session.snapshot()
        with self.assertRaises(ValueError):
            agent.session(scope="B", snapshot=saved, current=current)
        with self.assertRaises(ValueError):
            agent.session(scope="A", snapshot=saved)
        current.return_value = False
        restored = agent.session(scope="A", snapshot=saved, current=current)
        with self.assertRaises(ValueError):
            await AgentRun(agent, restored, scope="A").run("bypass")
        run = restored.turn()
        run.current = None
        with self.assertRaises(ValueError):
            await run.run("removed guard")
        self.assertEqual((await restored.run("next")).reason, "revoked")
        model.complete.assert_awaited_once()
        session.clear()
        with self.assertRaises(ValueError):
            await AgentRun(agent, session, scope="B").run("other owner")

    async def test_seeded_history_drops_opaque_state_unless_explicitly_retained(self):
        model = AsyncMock()
        model.complete.return_value = Reply("ok")
        agent = Agent(model)
        marker = object()
        seed = Message("assistant", "old", continuation=marker)
        for cap in (None, 100):
            for retain in (False, True):
                session = SessionState(
                    [seed], history_chars=cap, retain_continuations=retain
                )
                await AgentRun(agent, session).run("next")
                self.assertIs(
                    session.messages[0].continuation, marker if retain else None
                )
        session = agent.session(history_chars=100)
        session.messages.append(seed)
        await session.run("next")
        self.assertIsNone(session.messages[0].continuation)
        self.assertIs(seed.continuation, marker)

    async def test_unsettled_tokens_block_a_restored_capped_account(self):
        account = SharedBudget(Budget(tokens=10))
        model = AsyncMock()
        session = Agent(model).session(scope="A", shared=account)
        snapshots = []

        async def complete(_):
            snapshots.append(account.snapshot())
            with self.assertRaises(RuntimeError):
                session.snapshot()
            return Reply("ok", tokens=1)

        model.complete.side_effect = complete
        await session.run("work")
        restored = SharedBudget.restore(snapshots[0], limit=Budget())
        self.assertIsNone(restored.tokens)
        self.assertEqual(restored.remaining_tokens, 0)
        outcome = await Agent(model).session(shared=restored).run("retry")
        self.assertEqual(outcome.reason, "usage_missing")
        model.complete.assert_awaited_once()

    async def test_lower_ceiling_keeps_spent_calls_but_hides_tools(self):
        def read():
            return "ok"

        account = SharedBudget(Budget(tool_calls=2))
        account.claim(1)
        restored = SharedBudget.restore(account.snapshot(), limit=Budget(tool_calls=0))
        model = AsyncMock()
        model.complete.return_value = Reply("ok")
        await Agent(model, [tool(read)]).session(shared=restored).run("finish")
        self.assertFalse(model.complete.await_args.args[0].tools)
        self.assertEqual((restored.calls, restored.remaining_calls), (1, 0))

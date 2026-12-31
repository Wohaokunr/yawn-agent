from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Reply,
    SessionState,
    SharedBudget,
    ToolCall,
    Wait,
    tool,
)


def definition(effects):
    def save():
        effects.append(1)
        return "done"

    return tool(save, writes=True)


class Claims(IsolatedAsyncioTestCase):
    async def test_recheck_after_commit_and_before_handoff(self):
        effects = []
        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("id", "save", "{}"),))
        agent = Agent(model, [definition(effects)])
        permit = AsyncMock(return_value=True)

        def revoke(state):
            permit.return_value = False

        self.assertEqual(
            (await agent.session(permit=permit, persist=revoke).run("go")).reason,
            "revoked",
        )
        with self.assertRaisesRegex(ValueError, "Persistence"):
            await agent.session(persist=Mock(return_value=False)).run("go")
        permit.return_value = True

        def observer(event):
            if event.kind == "waiting":
                permit.return_value = False

        session = agent.session(
            permit=permit,
            review=lambda _: Wait("external", "save?", "v1"),
            on_event=observer,
        )
        result = await session.run("go")
        self.assertEqual(
            (result.waiting, result.reason, session.checkpoint), ((), "revoked", None)
        )
        self.assertFalse(effects)

    async def test_external_handoff_rechecks_commit_and_projects_answers(self):
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("a", "save", "{}"),)),
            Reply(tool_calls=(ToolCall("b", "save", "{}"),)),
            Reply("ok"),
        ]
        agent = Agent(model, [definition([])], project=lambda item, result: "short")
        permit = AsyncMock(return_value=True)

        def revoke(state):
            permit.return_value = False

        def review(item):
            return Wait("external", "save?", "v1")

        session = agent.session(permit=permit, review=review, persist=revoke)
        result = await session.run("save")
        self.assertEqual((result.reason, result.waiting), ("revoked", ()))
        session = agent.session(review=review)
        pending = await session.run("save")
        await session.resume({pending.waiting[0].id: "unprojected" * 2000})
        self.assertEqual(session.messages[-2].text, "short")

    async def test_crash_recovery_preserves_read_and_can_skip_later_writes(self):
        effects, records = [], []
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=(
                    ToolCall("a", "read", "{}"),
                    ToolCall("b", "save", "{}"),
                    ToolCall("c", "save", "{}"),
                )
            ),
            Reply("done"),
            Reply("verified first"),
        ]

        @tool
        def read():
            return "evidence"

        agent = Agent(model, [read, definition(effects)])
        await agent.session(persist=records.append).run("go")
        intent = records[0]
        self.assertEqual(intent.history[-3].text, "evidence")
        self.assertEqual([c.id for c in intent.operations], ["c"])
        session = agent.session(persist=records.append, checkpoint=intent)
        session.reconcile(intent.writes[0].id, outcome="success")
        result = await session.resume(inference_only=True)
        self.assertEqual(
            (result.text, result.dispatched, len(effects)), ("verified first", 2, 2)
        )
        self.assertFalse(model.complete.await_args.args[0].tools)

    async def test_rebinding_and_handoff_budget_fail_before_consumption(self):
        effects = []
        save = definition(effects)
        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("id", "save", "{}"),))

        def review(item):
            return Wait("external", "save?", "v1")

        agent = Agent(model, [save])
        session = agent.session(review=review)
        (pending,) = (await session.run("go")).waiting
        state = session.checkpoint
        assert state is not None
        for changed in [
            Agent(model, [replace(save, execute=AsyncMock())]),
            Agent(model, [save], Budget(rounds=1)),
        ]:
            with self.assertRaises(ValueError):
                await AgentRun(
                    changed, SessionState(checkpoint=state), review=review
                ).resume({pending.id: "done"})
        self.assertFalse(state._spent)
        self.assertFalse(effects)

    async def test_frozen_permissions_across_three_levels(self):
        effects = []
        definition_a = replace(definition(effects), group="group")
        agent = Agent(AsyncMock(), [definition_a])
        parent = AgentRun(
            agent, active_groups=frozenset({"group"}), shared=SharedBudget(Budget())
        )
        names = {"save"}
        child = parent.child(agent, allowed_tools=names)
        leaf = child.child(agent, allowed_tools=names)
        names.clear()
        self.assertEqual(leaf.allowed_tools, frozenset({"save"}))
        parent.activate()
        self.assertEqual(leaf.discover(), ())
        self.assertEqual((await leaf.run("go")).reason, "revoked")

    async def test_review_can_change_permission_before_dispatch(self):
        effects = []
        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("a", "save", "{}"),))
        permit = AsyncMock(return_value=True)
        revoke = False

        def review(_):
            if revoke:
                permit.return_value = False
            return Wait("confirm", "save?", "v1")

        session = Agent(model, [definition(effects)]).session(
            permit=permit, review=review
        )
        (pending,) = (await session.run("go")).waiting
        revoke = True
        result = await session.resume({pending.id: True})
        self.assertEqual(
            (result.reason, result.dispatched, effects), ("revoked", 0, [])
        )

    async def test_review_cannot_keep_a_revoked_read_grant(self):
        effects = []

        @tool
        def lookup() -> str:
            effects.append("read")
            return "private"

        permit = AsyncMock(return_value=True)

        def review(_):
            permit.return_value = False

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("one", "lookup", "{}"),)),
            Reply("unexpected"),
        ]
        session = Agent(model, [lookup]).session(permit=permit, review=review)
        result = await session.run("check")
        self.assertEqual((result.reason, effects), ("revoked", []))

    async def test_external_result_revoked_by_review_keeps_only_operation_id(self):
        effects = []
        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("a", "save", "{}"),))
        permit = AsyncMock(return_value=True)
        revoke = False

        def review(_):
            if revoke:
                permit.return_value = False
            return Wait("external", "save?", "v1")

        chat = Agent(model, [definition(effects)]).session(permit=permit, review=review)
        (pending,) = (await chat.run("go")).waiting
        revoke = True
        result = await chat.resume({pending.id: "private"})
        self.assertEqual(
            (result.reason, effects, model.complete.await_count), ("revoked", [], 1)
        )
        state = chat.checkpoint
        self.assertEqual((state.writes[0].id, state.history), (pending.id, ()))
        self.assertNotIn("private", state.dumps(lambda _: True))

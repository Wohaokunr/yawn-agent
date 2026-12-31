from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    Reply,
    SessionGroup,
    SessionState,
    ToolCall,
    Wait,
    tool,
)


class SessionOwnership(IsolatedAsyncioTestCase):
    async def test_second_roster_cannot_reinstate_a_revoked_session(self):
        model = AsyncMock()
        model.complete.return_value = Reply("ok")

        @tool
        def confidential() -> str:
            return "read"

        session = Agent(model, [confidential]).session()
        first, second = SessionGroup({"a": session}), SessionGroup({"a": session})
        await session.run("private")

        first.leave("a")
        self.assertFalse(session.turn().discover())
        second.leave("a")
        with self.assertRaises(ValueError):
            await session.run("blocked")
        model.complete.assert_awaited_once()

        session.clear()
        self.assertEqual(session.turn().discover(), (confidential.spec,))
        self.assertEqual((await session.run("fresh")).text, "ok")

    async def test_clear_during_save_keeps_external_result_after_an_earlier_write(self):
        model = AsyncMock()
        model.complete.return_value = Reply(
            tool_calls=tuple(
                ToolCall(key, "save", "{}") for key in ("local", "external")
            )
        )
        calls = []

        @tool(writes=True)
        def save():
            calls.append(1)
            return "recorded"

        def review(item):
            if item.call.id == "external":
                return Wait("external", "result?", "host")

        def persist(state):
            if any(isinstance(p.answer, str) for p in state.waiting):
                session.clear()

        def observe(event):
            if event.kind == "resumed":
                resumed.steer(kind="pause")

        agent, session = Agent(model, [save]), SessionState()
        first = await AgentRun(agent, session, review=review, persist=persist).run(
            "private"
        )
        (request,) = first.waiting
        resumed = AgentRun(
            agent, session, review=review, persist=persist, on_event=observe
        )
        result = await resumed.resume({request.id: "private result"})

        self.assertEqual((result.reason, calls), ("revoked", [1]))
        state = session.checkpoint
        assert state and state.reconciliation_only
        self.assertEqual([w.id for w in state.writes], [first.writes[0].id, request.id])
        self.assertNotIn("private", state.dumps(lambda _: True))

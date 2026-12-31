"""A saved write requires an active binding throughout receipt verification."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from yawn_agent import Agent, AgentRun, Reply, ToolCall, Wait, tool


class ReplayGrant(IsolatedAsyncioTestCase):
    async def test_group_closed_while_reauthorizing_a_receipt(self):
        for check in (1, 2):
            with self.subTest(check=check):
                await self.close_group(check)

    async def close_group(self, check):
        actions = []

        @tool(writes=True, group="ops")
        def save() -> str:
            actions.append("save")
            return "private receipt"

        @tool(writes=True, confirm=lambda _: Wait("confirm", "Send?", "next"))
        def send() -> str:
            actions.append("send")
            return "sent"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(
                tool_calls=(ToolCall("s", "save", "{}"), ToolCall("n", "send", "{}"))
            ),
            Reply("done"),
        ]
        agent = Agent(model, [save, send])
        groups = frozenset({"ops"})
        resuming = None

        async def current():
            nonlocal check
            if resuming is not None:
                check -= 1
                if check == 0:
                    resuming.activate()
            return True

        first = AgentRun(agent, active_groups=groups, current=current)
        waiting = await first.run("start")
        self.assertEqual(waiting.reason, "waiting")
        self.assertEqual(actions, ["save"])
        resuming = AgentRun(agent, first.session, active_groups=groups, current=current)
        result = await resuming.resume({waiting.waiting[0].id: True})
        self.assertEqual(result.reason, "revoked")
        self.assertFalse(result.writes)
        self.assertEqual(actions, ["save"])
        model.complete.assert_awaited_once()

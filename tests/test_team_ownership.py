"""Ownership boundaries shared by host calls and autonomous delegation."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from yawn_agent import Agent, ModelError, Reply, SessionGroup, Team, WorkerPool


class TeamOwnership(IsolatedAsyncioTestCase):
    async def test_rejoining_in_capacity_callback_does_not_acquire_the_old_request(
        self,
    ):
        model = AsyncMock()
        model.complete.return_value = Reply("new")
        seat = Agent(model).session()
        changed = False

        def limits():
            nonlocal changed
            if not changed:
                changed = True
                team.leave("A")
                team.join("A", seat)
            return 1, 1

        team = SessionGroup({"A": seat}, pool=WorkerPool(limits))
        old = await team.collect({"A": "private"})
        self.assertEqual(old["A"].reason, "revoked")
        model.complete.assert_not_called()
        self.assertFalse(seat.messages)
        fresh = await team.collect({"A": "next"})
        self.assertEqual(fresh["A"].text, "new")

    async def test_goal_observer_only_receives_assigned_members(self):
        events = []
        other = AsyncMock()
        other.complete.return_value = Reply("independent")

        async def answer(request):
            manual = await thread["B"].run("host-owned task")
            self.assertEqual(manual.text, "independent")
            return Reply("done")

        lead = Agent(AsyncMock(complete=answer), name="A")
        peer = Agent(other, name="B")
        thread = Team(members=[lead, peer], leader=lead, peers={}).session()
        result = await thread.run("goal", on_event=events.append)
        self.assertTrue(result.committed)
        self.assertEqual({event.member for event in events}, {"A"})
        self.assertEqual(events[-1].kind, "team_end")
        self.assertEqual(thread.shared.rounds, 2)

    async def test_departure_during_notice_guard_stops_before_the_next_guard(self):
        agent = Agent(AsyncMock())
        other = AsyncMock(return_value=True)

        async def withdraw():
            team.leave("A")
            return True

        team = SessionGroup(
            {
                "A": agent.session(current=withdraw),
                "B": agent.session(current=other),
            }
        )
        with self.assertRaisesRegex(ModelError, "revoked"):
            await team.tell("private")
        other.assert_not_awaited()
        self.assertFalse(team["B"].messages)

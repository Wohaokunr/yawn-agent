import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from yawn_agent import (
    Agent,
    Budget,
    Reply,
    SharedBudget,
    ToolCall,
    ToolLimits,
    Wait,
    tool,
)


class TaskBudgets(unittest.IsolatedAsyncioTestCase):
    def test_reconstruction_cannot_enlarge_task_limit(self):
        old = Budget(
            rounds=5, seconds=8, tool_calls=2, tokens=10, batch=ToolLimits(2, 20)
        )
        current = Budget(rounds=7, model_seconds=3, tool_calls=1)
        limit, remaining = current.remaining(
            original=old, rounds=2, tool_calls=1, seconds=1, tokens=7
        )
        self.assertEqual((limit.rounds, limit.seconds, limit.tool_calls), (5, 8, 1))
        self.assertEqual(
            remaining,
            Budget(
                rounds=3,
                seconds=7,
                tool_calls=0,
                tokens=3,
                model_seconds=3,
                batch=old.batch,
            ),
        )
        self.assertIsNone(
            current.remaining(
                original=limit, rounds=2, tool_calls=1, seconds=1, tokens=None
            )[1]
        )
        with self.assertRaises(asyncio.TimeoutError):
            current.remaining(original=limit, rounds=3, tool_calls=1, seconds=8)

    async def test_child_handoff_wait_does_not_consume_shared_time_or_reclaim(self):
        @tool
        def remote():
            raise AssertionError

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("x", "remote", "{}"),)),
            Reply("done"),
        ]
        member = Agent(model, tools=[remote])
        meter = SharedBudget(Budget(rounds=2, seconds=10, tool_calls=1))
        parent = member.session(
            review=lambda _: Wait("external", "run", "v1"), shared=meter
        ).turn()
        allowed = frozenset({"remote"})
        with patch("yawn_agent.budget.monotonic", return_value=1) as now:
            child = parent.child(member, allowed_tools=allowed)
            (pending,) = (await child.run("work")).waiting
            self.assertEqual(meter.calls, 1)
            now.return_value = 1000
            resumed = parent.child(
                member, allowed_tools=allowed, checkpoint=child.session.checkpoint
            )
            answer = await resumed.resume({pending.id: "ok"})
            self.assertEqual((answer.text, meter.calls, meter.rounds), ("done", 1, 2))
            with self.assertRaises(ValueError):
                await parent.child(
                    member, allowed_tools=allowed, checkpoint=child.session.checkpoint
                ).resume({pending.id: "ok"})

    def test_parallel_time_charged_once(self):
        meter = SharedBudget(Budget(seconds=8))
        with patch("yawn_agent.budget.monotonic", return_value=10) as now:
            with meter.active() as total:
                self.assertEqual(total, 8)
                now.return_value = 12
                with meter.active() as left:
                    self.assertEqual(left, 6)
                    now.return_value = 13
                now.return_value = 14
            self.assertEqual(meter.elapsed, 4)

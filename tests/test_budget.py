import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    ContextWindow,
    ModelError,
    Reply,
    SharedBudget,
    ToolCall,
    ToolLimits,
    Wait,
    tool,
)


class TaskBudgets(unittest.IsolatedAsyncioTestCase):
    def test_budget_is_a_complete_grant_and_replace_changes_only_one_field(self):
        from dataclasses import replace

        original = Budget(rounds=20, batch=ToolLimits(parallel=8))
        full = Budget(tokens=100).tightened(original)
        self.assertEqual((full.rounds, full.batch.parallel), (8, 4))
        narrowed = replace(original, tokens=100).tightened(original)
        self.assertEqual(
            (narrowed.rounds, narrowed.batch.parallel, narrowed.tokens), (20, 8, 100)
        )

    async def test_partial_meter_never_funds_a_token_capped_retry(self):
        model = AsyncMock()
        model.complete.side_effect = [
            Reply("ok", tokens=None, attempts=2, reported_tokens=3),
            Reply("ok", tokens=5, attempts=1, reported_tokens=5),
            ModelError("busy", attempts=2, reported_tokens=4),
        ]
        agent = Agent(model, budget=Budget(tokens=10))
        first = await agent.session().run("partial")
        self.assertEqual(
            (first.reason, first.tokens, first.reported_tokens),
            ("usage_missing", None, 3),
        )
        full = await agent.session().run("full")
        self.assertEqual((full.tokens, full.reported_tokens), (5, 5))
        run = agent.session().turn()
        with self.assertRaises(ModelError):
            await run.run("failed")
        self.assertEqual((run.result.tokens, run.result.reported_tokens), (None, 4))

    async def test_shared_partial_meter_matches_result_end_and_snapshot(self):
        model = AsyncMock()
        model.complete.side_effect = [
            Reply("first", tokens=5, input_tokens=3, output_tokens=2, attempts=2),
            ModelError("busy", reported_tokens=2, input_tokens=1, attempts=1),
        ]
        events = []
        shared = SharedBudget(Budget(tokens=20))
        session = Agent(model).session(shared=shared, on_event=events.append)
        await session.run("start")
        turn = session.turn()
        with self.assertRaises(ModelError):
            await turn.run("finish")
        self.assertEqual(events[-1].kind, "end")
        for observation in (turn.result, events[-1]):
            self.assertEqual(
                (
                    observation.tokens,
                    observation.reported_tokens,
                    observation.input_tokens,
                    observation.output_tokens,
                    observation.attempts,
                ),
                (None, 2, 1, None, 1),
            )
        restored = SharedBudget.restore(shared.snapshot(), limit=Budget())
        for account in (shared, restored):
            self.assertEqual(
                (
                    account.tokens,
                    account.reported_tokens,
                    account.input_tokens,
                    account.output_tokens,
                    account.attempts,
                ),
                (None, 7, 4, None, 3),
            )
            self.assertEqual(account.remaining_tokens, 0)
        self.assertEqual((await session.run("retry")).reason, "usage_missing")
        self.assertEqual(model.complete.await_count, 2)

    def test_shared_legacy_and_malformed_usage(self):
        account = SharedBudget(Budget())
        original = account.snapshot()
        for key in ("input_tokens", "output_tokens", "reported_tokens", "attempts"):
            original.pop(key)
        original["tokens"] = 3
        restored = SharedBudget.restore(original, limit=Budget())
        self.assertEqual(
            (restored.reported_tokens, restored.output_tokens, restored.attempts),
            (3, None, None),
        )
        for key, value in (
            ("output_tokens", True),
            ("reported_tokens", 2),
            ("attempts", -1),
        ):
            with self.assertRaises(ValueError):
                SharedBudget.restore({**original, key: value}, limit=Budget())

    async def test_failed_preparation_does_not_take_the_last_round(self):
        model = AsyncMock()
        model.complete.return_value = Reply("done", tokens=1, attempts=1)
        shared = SharedBudget(Budget(rounds=1, tokens=8))
        session = Agent(model, window=ContextWindow(chars=32)).session(shared=shared)
        failed = await session.run("x" * 100)
        self.assertEqual(
            (failed.reason, failed.rounds, failed.attempts), ("context_limit", 0, 0)
        )
        blocked = (
            await Agent(model, estimate_input=lambda _: 8)
            .session(shared=shared)
            .run("x")
        )
        self.assertEqual(
            (blocked.reason, shared.rounds, shared.tokens), ("budget", 0, 0)
        )
        answer = await session.run("ok")
        self.assertEqual((answer.reason, shared.rounds, shared.tokens), ("stop", 1, 1))
        model.complete.assert_awaited_once()

    async def test_cancel_or_revoke_in_meter_queue_cannot_spend_a_round(self):
        for cancel in (True, False):
            shared = SharedBudget(Budget(rounds=1, tokens=8))
            model = AsyncMock()
            queued = asyncio.Event()
            live = asyncio.Event()
            live.set()

            async def current(ready=queued, access=live):
                ready.set()
                return access.is_set()

            session = Agent(model).session(current=current, shared=shared)
            async with shared._meter:
                task = asyncio.create_task(session.run("x"))
                await queued.wait()
                live.clear()
                if cancel:
                    task.cancel()
            if cancel:
                with self.assertRaises(asyncio.CancelledError):
                    await task
            else:
                self.assertEqual((await task).reason, "revoked")
            self.assertEqual((shared.rounds, shared.tokens), (0, 0))
            model.complete.assert_not_awaited()

    async def test_slow_local_preparation_cannot_starve_another_member(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def context(step):
            entered.set()
            await release.wait()
            return ()

        shared = SharedBudget(Budget(rounds=1, tokens=5))
        model = AsyncMock()
        model.complete.return_value = Reply("ok", tokens=1)
        slow = Agent(model, context=context, window=ContextWindow(chars=32))
        task = asyncio.create_task(slow.session(shared=shared).run("x" * 100))
        await entered.wait()
        self.assertEqual(
            (
                await asyncio.wait_for(
                    Agent(model).session(shared=shared).run("short"), 1
                )
            ).reason,
            "stop",
        )
        release.set()
        self.assertEqual((await task).reason, "context_limit")
        self.assertEqual(shared.rounds, 1)
        model.complete.assert_awaited_once()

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
        with patch("yawn_agent.budget.perf_counter", return_value=1) as now:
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

    async def test_final_round_uses_the_actual_shared_claim(self):
        barrier = asyncio.Event()
        waiting = 0
        dispatched = []

        @tool
        def read():
            dispatched.append(True)
            return "ok"

        meter = SharedBudget(Budget(rounds=2))
        model = AsyncMock()
        model.complete.side_effect = (
            Reply("done"),
            Reply(tool_calls=(ToolCall("a", "read", "{}"),)),
        )
        agent = Agent(model, [read])

        async def work():
            checks = 0

            async def current():
                nonlocal checks, waiting
                checks += 1
                if checks == 2:
                    waiting += 1
                    if waiting == 2:
                        barrier.set()
                    await barrier.wait()
                return True

            return await agent.session(shared=meter, current=current).run("go")

        await asyncio.wait_for(asyncio.gather(work(), work()), 1)
        self.assertFalse(dispatched)
        self.assertFalse(model.complete.await_args.args[0].tools)

    async def test_deactivation_removes_delegated_access(self):
        def read():
            raise AssertionError

        model = AsyncMock()
        agent = Agent(model, [tool(read, group="records")])
        root = AgentRun(
            agent, shared=SharedBudget(Budget()), active_groups=frozenset({"records"})
        )
        child = root.child(agent, allowed_tools=frozenset({"read"}))
        root.activate()
        self.assertEqual((await child.run("read")).reason, "revoked")
        model.complete.assert_not_awaited()

    def test_parallel_time_charged_once(self):
        meter = SharedBudget(Budget(seconds=8))
        with patch("yawn_agent.budget.perf_counter", return_value=10) as now:
            with meter.active() as total:
                self.assertEqual(total, 8)
                now.return_value = 12
                with meter.active() as left:
                    self.assertEqual(left, 6)
                    now.return_value = 13
                now.return_value = 14
            self.assertEqual(meter.elapsed, 4)

    def test_account_format_requires_an_integer(self):
        account = SharedBudget(Budget())
        for version in (True, 1.0, 2):
            with self.assertRaises(ValueError):
                SharedBudget.restore(
                    dict(account.snapshot(), format=version), limit=Budget()
                )

    async def test_exact_charge_closes_every_continuation(self):
        for mode in ("note", "correct", "regenerate", "tool", "plan"):
            for pooled in (False, True):
                await self._exact_charge(mode, pooled)

    async def _exact_charge(self, mode, pooled):
        from yawn_agent import RunPlan

        budget = Budget(tokens=5)
        receipts, offers = [], []

        async def complete(step):
            offers.append((step.remaining_tokens, step.max_output_tokens))
            if mode in {"note", "correct"}:
                receipts.append(run.steer("update", kind=mode))
            if mode == "tool":
                return Reply(tool_calls=(ToolCall("x", "save", "{}"),), tokens=5)
            return Reply("old", tokens=5)

        def save():
            self.fail("Dispatched without a budget")

        model = AsyncMock()
        model.complete.side_effect = complete
        agent = (
            RunPlan(complete=complete, budget=budget)
            if mode == "plan"
            else Agent(model, [tool(save, writes=True)], budget)
        )
        run = AgentRun(
            agent,
            shared=SharedBudget(budget) if pooled else None,
            regenerate=lambda _: True,
        )
        result = await run.run()
        self.assertEqual(
            (offers, result.reason, result.tokens), ([(5, 5)], "budget", 5)
        )
        self.assertTrue(all(r.status == "unconsumed" for r in receipts))

    async def test_tighter_resume_and_missing_usage_block_dispatch(self):
        def save():
            self.fail("No quota")

        for charge, expected in ((2, "budget"), (None, "usage_missing")):
            model = AsyncMock()
            model.complete.return_value = Reply(
                tool_calls=(ToolCall("x", "save", "{}"),), tokens=charge
            )
            session = Agent(model, [tool(save, writes=True)]).session(
                review=lambda _: Wait("confirm", "save", "target")
            )
            (pending,) = (await session.run("start")).waiting
            result = await session.turn(budget=Budget(tokens=2)).resume(
                {pending.id: True}
            )
            self.assertEqual(
                (result.reason, result.tokens, result.dispatched), (expected, charge, 0)
            )
            model.complete.assert_awaited_once()

    async def test_queued_write_rechecks_balance_after_thread_admission(self):
        for limit in (Budget(tokens=5), Budget(rounds=2)):
            await self._queued_write(limit)

    async def _queued_write(self, limit):
        def save():
            self.fail("Dispatched after another member spent the balance")

        entered = asyncio.Event()

        async def permit(call):
            entered.set()
            return True

        definition = tool(save, writes=True, thread_limit=1)
        account = SharedBudget(limit)
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("x", "save", "{}"),), tokens=1),
            Reply("ok", tokens=4),
        ]
        async with definition._slots.slot("save"):
            task = asyncio.create_task(
                Agent(model, [definition])
                .session(shared=account, permit=permit)
                .run("write")
            )
            await entered.wait()
            self.assertEqual(
                (await Agent(model).session(shared=account).run("other")).reason, "stop"
            )
        result = await task
        self.assertEqual(
            (result.reason, result.dispatched, account.calls, account.tokens),
            ("budget", 0, 0, 5),
        )

    async def test_expired_shared_offer_is_not_a_new_handoff(self):
        for kind in ("confirm", "external"):
            await self._expired_handoff(kind)

    async def _expired_handoff(self, kind):
        account = SharedBudget(Budget(tokens=5, rounds=2))
        checks = 0
        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("x", "save", "{}"),), tokens=1),
            Reply("other", tokens=4),
        ]

        def save():
            self.fail("No grant")

        async def permit(_):
            nonlocal checks
            checks += 1
            if checks == 2:
                await Agent(model).session(shared=account).run("parallel")
            return True

        session = Agent(model, [tool(save, writes=True)]).session(
            shared=account, permit=permit, review=lambda _: Wait(kind, "ok?", "v1")
        )
        result = await session.run("go")
        self.assertEqual(result.reason, "budget")
        self.assertFalse(session.checkpoint or result.waiting)

    async def test_late_model_answer_is_billed_but_never_committed(self):
        async def complete(_):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return Reply("late", tokens=3, attempts=1)

        model = AsyncMock()
        model.complete.side_effect = complete
        shared = SharedBudget(Budget(tokens=5))
        run = (
            Agent(model, budget=Budget(model_seconds=0.05))
            .session(shared=shared)
            .turn()
        )
        with self.assertRaises(asyncio.TimeoutError):
            await run.run("go")
        assert run.result
        self.assertEqual(
            (run.result.tokens, shared.tokens, run.result.attempts), (3, 3, 1)
        )
        self.assertFalse(run.result.text or run.session.messages)

    async def test_model_deadline_also_covers_synchronous_input_estimation(self):
        from time import sleep

        def estimate(_):
            sleep(0.06)
            return 1

        model = AsyncMock()
        session = Agent(
            model, budget=Budget(tokens=4, model_seconds=0.03), estimate_input=estimate
        ).session()
        with self.assertRaises(asyncio.TimeoutError):
            await session.run("go")
        model.complete.assert_not_awaited()

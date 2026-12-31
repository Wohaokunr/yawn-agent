import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from yawn_agent import (
    AgentRun,
    Budget,
    ReadCache,
    Reply,
    RunPlan,
    ToolCall,
    ToolOutput,
    WriteInProgress,
    WriteLedger,
    anchored_window,
    call_key,
    compact_tools,
    ready_tasks,
    run_team,
)


def batch(*names):
    return Reply(
        tool_calls=tuple(ToolCall(str(i), name, "{}") for i, name in enumerate(names))
    )


class Plans(unittest.IsolatedAsyncioTestCase):
    async def test_replay_extends_the_actual_next_round_offer(self):
        async def complete(step):
            if step.index == 2:
                return Reply("done")
            return Reply(tool_calls=(ToolCall(str(step.index), "read", "{}"),))

        plan = RunPlan(
            complete=complete,
            budget=Budget(rounds=2),
            preflight=lambda _: True,
            execute=AsyncMock(return_value=ToolOutput("ok")),
            replay=AsyncMock(return_value=3),
        )
        result = await AgentRun(plan).run()
        self.assertEqual(
            (result.reason, result.rounds, result.text), ("stop", 3, "done")
        )

    def test_claimant_owns_release_and_settled_snapshots(self):
        ledger = WriteLedger()
        items = [1]
        args: dict[str, object] = {"items": items}
        key = call_key("write", args)
        self.assertIsNone(ledger.claim(key))
        with self.assertRaises(WriteInProgress):
            ledger.claim(key)
        ledger.release(key)
        self.assertIsNone(ledger.claim(key))
        ledger.record(key, args)
        items.append(2)
        ledger.release(key)
        stored = ledger.claim(key)
        assert stored is not None
        stored["items"].append(3)
        self.assertEqual(ledger.claim(key), {"items": [1]})

    async def test_prepared_run_carries_live_check_and_remaining_budget(self):
        current = AsyncMock(return_value=True)
        observed = []

        captured = []

        async def complete(step):
            if captured:
                self.assertFalse(await captured[-1]())
            self.assertTrue(await step.current())
            captured.append(step.current)
            observed.append((step.remaining_calls, step.remaining_tokens))
            if not step.index:
                return Reply(tool_calls=(ToolCall("a", "read", "{}"),), tokens=2)
            return Reply("answer", tokens=3)

        result = await AgentRun(
            RunPlan(
                complete=complete,
                budget=Budget(rounds=2, tokens=5, tool_calls=1),
                execute=AsyncMock(return_value=ToolOutput("ok")),
                replay=lambda *_: None,
                preflight=lambda _: True,
            ),
            current=current,
        ).run()
        self.assertFalse(await captured[-1]())
        self.assertEqual(observed, [(1, 5), (0, 3)])
        self.assertEqual((result.text, result.tokens), ("answer", 5))

    async def test_repair_cache_write_and_terminal_prefix(self):
        replayed = []
        settled = []
        effects = []
        replies = iter(
            [
                batch("other", "hidden"),
                Reply(
                    tool_calls=(ToolCall("a", "read", "{}"), ToolCall("b", "read", "{"))
                ),
                Reply(
                    tool_calls=tuple(
                        ToolCall(str(i + 2), name, "{}")
                        for i, name in enumerate(
                            ["read", "read", "write", "read", "send", "write"]
                        )
                    ),
                    continuation=object(),
                ),
            ]
        )

        async def execute(item):
            effects.append(item.call.name)
            return ToolOutput("ok", stop=item.call.name == "send")

        async def complete(step):
            if step.index == 2:
                self.assertFalse(step.final)
                self.assertEqual(step.settled_tools, {"other"})
            return next(replies)

        def observer(event):
            raise ValueError

        async def settle(reply, values):
            replayed.append((reply, values))
            settled.append(len(replayed))
            return 4

        run = AgentRun(
            RunPlan(
                budget=Budget(rounds=3),
                complete=complete,
                execute=execute,
                preflight=lambda item: (
                    ToolOutput("not_allowed") if item.call.name == "hidden" else True
                ),
                repair=lambda call, reason: reason,
                replay=settle,
            ),
            reads=ReadCache(
                lambda name, args: call_key(name, args) if name == "read" else None,
                lambda step: f"seen {step}",
            ),
            on_event=observer,
        )
        result = await run.run()
        self.assertEqual(result.reason, "stopped")
        self.assertEqual(effects, ["other", "read", "write", "read", "send"])
        self.assertEqual(replayed[0][1], ("ok", "not_allowed"))
        self.assertEqual(replayed[1][1], ("batch_rejected", "invalid_args"))
        self.assertEqual(replayed[2][1], ("ok", "seen 3", "ok", "ok", "ok"))
        self.assertEqual(len(replayed[2][0].tool_calls), 5)
        self.assertIsNone(replayed[2][0].continuation)
        self.assertEqual(settled, [1, 2, 3])
        self.assertEqual(run.calls, 9)
        self.assertEqual(run.settled_tools, {"read", "other", "write", "send"})
        self.assertEqual([e.kind for e in run.events].count("reused"), 1)

    async def test_read_cache_hit_is_not_a_dispatch_of_another_tool(self):
        execute = AsyncMock(return_value=ToolOutput("ok"))
        run = AgentRun(
            RunPlan(
                complete=AsyncMock(side_effect=[batch("read", "alias"), Reply("ok")]),
                preflight=lambda _: True,
                execute=execute,
                replay=lambda *_: None,
            ),
            reads=ReadCache(lambda *_: "same-resource", lambda _: "see above"),
        )
        self.assertEqual((await run.run()).reused, 1)
        self.assertEqual(run.settled_tools, {"read"})
        execute.assert_awaited_once()

    async def test_settlement_needs_successful_replay_and_commit(self):
        async def commit(*_):
            self.assertFalse(run.settled_tools)
            raise OSError

        run = AgentRun(
            RunPlan(
                complete=AsyncMock(return_value=batch("read")),
                preflight=lambda _: True,
                execute=AsyncMock(return_value=ToolOutput("ok")),
                replay=commit,
            )
        )
        with self.assertRaises(OSError):
            await run.run()
        self.assertFalse(run.settled_tools)

    async def test_closing_tools_replays_only_the_completed_prefix_then_wraps_up(self):
        calls = Reply(
            tool_calls=batch("preview", "write").tool_calls, continuation=object()
        )
        for close_at in ("model", "permit", "tool"):
            complete = AsyncMock(side_effect=[calls, Reply("done")])
            permit = AsyncMock(return_value=True)
            execute = AsyncMock(return_value=ToolOutput("confirm"))
            settle = AsyncMock(return_value=None)
            replay = Mock(side_effect=lambda *_, settle=settle: settle())
            gate = {"model": complete, "permit": permit, "tool": execute}[close_at]
            run = AgentRun(
                RunPlan(
                    complete=complete,
                    execute=execute,
                    preflight=lambda _: True,
                    replay=replay,
                ),
                permit=permit,
                stop_tools=lambda gate=gate: gate.await_count > 0,
            )
            self.assertEqual((await run.run()).text, "done")
            first, last = [call.args[0] for call in complete.await_args_list]
            self.assertFalse(first.final)
            self.assertTrue(last.final and last.stopped_early)
            self.assertEqual(run.calls, 1 if close_at == "tool" else 0)
            self.assertEqual(permit.await_count, 0 if close_at == "model" else 1)
            self.assertEqual(execute.await_count, run.calls)
            self.assertEqual(settle.await_count, run.calls)
            if run.calls:
                replay.assert_called_once_with(batch("preview"), ("confirm",))
                self.assertIsNone(replay.call_args.args[0].continuation)
            else:
                replay.assert_not_called()

    async def test_permit_denial_settles_only_the_executed_prefix(self):
        calls = Reply(
            tool_calls=batch("write", "restricted", "later").tool_calls,
            continuation=object(),
        )
        execute = AsyncMock(return_value=ToolOutput("received"))
        settle = AsyncMock(return_value=None)
        replay = Mock(side_effect=lambda *_, settle=settle: settle())
        plan = RunPlan(
            complete=AsyncMock(return_value=calls),
            execute=execute,
            preflight=lambda _: True,
            replay=replay,
        )
        run = AgentRun(plan, permit=AsyncMock(side_effect=[True, False]))
        self.assertEqual((await run.run()).reason, "stopped")
        self.assertEqual(run.calls, 1)
        execute.assert_awaited_once()
        replay.assert_called_once_with(batch("write"), ("received",))
        self.assertIsNone(replay.call_args.args[0].continuation)
        settle.assert_awaited_once()
        denied = AgentRun(plan, permit=AsyncMock(return_value=False))
        self.assertEqual((await denied.run()).reason, "stopped")
        self.assertEqual(denied.calls, 0)
        replay.assert_called_once()
        settle.assert_awaited_once()
        permit = AsyncMock(side_effect=[True, False])

        async def current():
            return permit.await_count < 2

        revoked = AgentRun(plan, permit=permit, current=current)
        self.assertEqual((await revoked.run()).reason, "revoked")
        replay.assert_called_once()
        settle.assert_awaited_once()

    async def test_revocation_discards_batch_and_blocks_next_call(self):
        current = True
        writes = []

        async def execute(item):
            nonlocal current
            current = False
            writes.append(item.call.name)
            return ToolOutput("private")

        async def check():
            return current

        plan = RunPlan(
            complete=AsyncMock(return_value=batch("first", "second")),
            execute=execute,
            preflight=lambda *_: True,
            replay=lambda *_: self.fail(),
        )
        run = AgentRun(plan, current=check)
        result = await run.run()
        self.assertEqual((writes, result.reason), (["first"], "revoked"))
        self.assertEqual(run.calls, 1)

    async def test_hard_denial_rejects_prefix_and_never_retries(self):
        execute = AsyncMock()
        complete = AsyncMock(return_value=batch("first", "hidden"))
        plan = RunPlan(
            complete=complete,
            execute=execute,
            preflight=lambda item: item.call.name == "first",
            replay=lambda *_: self.fail(),
            repair=lambda *_: self.fail(),
        )
        self.assertEqual((await AgentRun(plan).run()).reason, "invalid_calls")
        complete.assert_awaited_once()
        complete.return_value = Reply(tool_calls=(ToolCall("a", "hidden", "{"),))
        restricted = AgentRun(plan, allowed_tools=frozenset({"first"}))
        self.assertEqual((await restricted.run()).reason, "invalid_calls")
        self.assertEqual(restricted.events[-1].kind, "denied")
        execute.assert_not_called()

    async def test_call_limit_keeps_only_explicit_control_tools_available(self):
        execute = AsyncMock(return_value=ToolOutput("ok"))
        replay = Mock(return_value=None)
        complete = AsyncMock(
            side_effect=[
                batch("read", "write", "progress"),
                Reply(tool_calls=(ToolCall("end", "finish", "{}"),)),
            ]
        )
        plan = RunPlan(
            budget=Budget(rounds=2, tool_calls=1),
            complete=complete,
            execute=execute,
            preflight=lambda _: True,
            replay=replay,
            repair=lambda _, reason: reason,
            control_tools=frozenset({"progress", "finish"}),
            final_tools=frozenset({"finish"}),
        )
        await AgentRun(plan).run()
        self.assertEqual(
            [entry.args[0].call.name for entry in execute.await_args_list],
            ["read", "progress", "finish"],
        )
        self.assertEqual(replay.call_args_list[0].args[1], ("ok", "budget", "ok"))
        assert complete.await_args is not None
        self.assertEqual(complete.await_args.args[0].remaining_calls, 0)

    async def test_final_and_budget_guards(self):
        execute = AsyncMock(return_value=ToolOutput("ok", stop=True))
        for names in (("finish", "write"), ("write",)):
            plan = RunPlan(
                budget=Budget(rounds=1),
                complete=AsyncMock(return_value=batch(*names)),
                final_tools=frozenset({"finish"}),
                preflight=lambda *_: True,
                execute=execute,
                replay=lambda *_: self.fail(),
            )
            self.assertTrue((await AgentRun(plan).run()).exhausted)
        execute.assert_not_awaited()
        finish = RunPlan(
            budget=Budget(rounds=1),
            complete=AsyncMock(return_value=batch("finish")),
            final_tools=frozenset({"finish"}),
            preflight=lambda _: True,
            execute=execute,
            replay=lambda *_: None,
        )
        self.assertTrue(
            (await AgentRun(finish, stop_tools=lambda: True).run()).exhausted
        )
        self.assertEqual((await AgentRun(finish).run()).reason, "stopped")
        execute.assert_awaited_once()

    def test_anchor_and_compaction_preserve_recent_content(self):
        data = [{"role": "user", "content": str(i)} for i in range(6)]
        window = anchored_window(data, budget=5, max_count=5)
        again = anchored_window(data, budget=10, max_count=8, previous=window.anchor)
        self.assertEqual(again.messages, data[1:])
        self.assertEqual(again.reason, "kept")
        old = [
            {"role": "tool", "content": "abc", "tool_call_id": str(i)} for i in range(3)
        ]
        snapshot = old.copy()
        notify = Mock()
        self.assertEqual(
            compact_tools(
                old, budget=7, keep_recent=1, shorten=lambda _: "x", on_compact=notify
            ),
            2,
        )
        notify.assert_called_once_with({"0", "1"})
        self.assertEqual([row["content"] for row in snapshot], ["abc"] * 3)
        self.assertEqual(old[-1]["content"], "abc")

    def test_compaction_counts_arguments_without_mutating_the_call(self):
        call = {"function": {"name": "write", "arguments": "x" * 50}}
        history = [
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "content": "old result"},
            {"role": "user", "content": "new"},
        ]
        self.assertEqual(
            compact_tools(history, budget=55, keep_recent=1, shorten=lambda _: "short"),
            1,
        )
        self.assertEqual(call["function"]["arguments"], "x" * 50)
        self.assertEqual(history[1]["content"], "short")

    async def test_team_revocation_drains_siblings_before_return(self):
        self.assertEqual(ready_tasks({"a": [], "b": ["a"]}, completed={"a"}), ["b"])
        with self.assertRaises(ValueError):
            ready_tasks({"a": ["b"], "b": ["a"]})
        with self.assertRaises(ValueError):
            ready_tasks({"a": ["unknown"]})
        started = asyncio.Event()
        drained = asyncio.Event()

        async def work(name):
            if name == "fast":
                await started.wait()
                return
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                drained.set()

        result = await run_team(
            lambda: (["fast", "slow"], False),
            work,
            lambda _: self.fail(),
            current=AsyncMock(side_effect=[True, False]),
        )
        self.assertFalse(result)
        self.assertTrue(drained.is_set())

    async def test_round_scoped_cache_invalidation_expires_on_return(self):
        steps = []
        execute = AsyncMock(return_value=ToolOutput("data"))

        async def complete(step):
            steps.append(step)
            if step.index == 1:
                steps[0].forget_reads({"0"})  # no authority after completion
            elif step.index == 2:
                step.forget_reads({"0"})
            elif step.index == 3:
                return Reply("ok")
            return Reply(tool_calls=(ToolCall(str(step.index), "read", "{}"),))

        result = await AgentRun(
            RunPlan(
                complete=complete,
                execute=execute,
                preflight=lambda _: True,
                replay=lambda *_: None,
            ),
            reads=ReadCache(call_key, lambda _: "cached"),
        ).run()
        self.assertEqual(
            (result.dispatched, result.reused, execute.await_count), (2, 1, 2)
        )

    async def test_budget_lost_during_batch_replays_the_completed_prefix(self):
        from yawn_agent import SharedBudget

        shared = SharedBudget(Budget(tool_calls=2))
        outputs = []

        async def execute(item):
            shared.claim(1)  # another member claims the last slot
            return ToolOutput("done")

        plan = RunPlan(
            complete=AsyncMock(return_value=batch("first", "second")),
            preflight=lambda _: True,
            execute=execute,
            replay=lambda reply, values: outputs.append((reply.tool_calls, values)),
        )
        run = AgentRun(plan, shared=shared)
        result = await run.run()
        self.assertEqual((result.reason, result.dispatched), ("budget", 1))
        self.assertEqual(outputs, [(batch("first").tool_calls, ("done",))])
        self.assertEqual(run.settled_tools, {"first"})

    async def test_sync_replay_cannot_publish_success_after_revocation(self):
        current = AsyncMock(return_value=True)

        def commit(*_):
            current.return_value = False

        run = AgentRun(
            RunPlan(
                complete=AsyncMock(return_value=batch("send")),
                preflight=lambda _: True,
                execute=AsyncMock(return_value=ToolOutput("sent", stop=True)),
                replay=commit,
            ),
            current=current,
        )
        result = await run.run()
        self.assertEqual(
            (result.reason, result.dispatched, run.settled_tools),
            ("revoked", 1, frozenset()),
        )

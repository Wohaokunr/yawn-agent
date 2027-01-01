import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    ContextWindow,
    Message,
    ModelError,
    Reply,
    SessionGroup,
    SessionState,
    SharedBudget,
    ToolCall,
    ToolOutput,
    Wait,
    WorkerPool,
    ready_tasks,
    run_team,
    tool,
)
from yawn_agent.context import _chars


class PoolMap(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_ordered_without_sessions(self):
        pool = WorkerPool(lambda: (2, 1), max_waiting=0)
        ready = asyncio.Event()
        done = []
        high = 0
        baseline = len(asyncio.all_tasks())

        async def work(value):
            nonlocal high
            high = max(high, len(asyncio.all_tasks()) - baseline)
            if value == 0:
                await ready.wait()
            else:
                ready.set()
            done.append(value)
            return value * 2

        inputs = {str(i): i for i in range(40)}
        results = await pool.map(work, inputs)
        self.assertNotEqual(done[0], 0)
        self.assertEqual(list(results), list(inputs))
        self.assertEqual(list(results.values()), list(range(0, 80, 2)))
        self.assertLessEqual(high, 2)
        self.assertFalse(pool._active or pool._waiting)
        self.assertEqual(await pool.map(work, {}), {})

    async def test_first_failure_stops_queue_and_joins_cleanup(self):
        pool = WorkerPool(lambda: (2, 1))
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def work(value):
            if value == 1:
                await started.wait()
                raise LookupError("failed")
            self.assertEqual(value, 2)
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                stopped.set()

        with self.assertRaisesRegex(LookupError, "failed"):
            await pool.map(work, dict(enumerate([1, 2, 3])))
        self.assertTrue(stopped.is_set())
        self.assertFalse(pool._active or pool._waiting)

    async def test_map_shares_per_key_limit_with_manual_slots(self):
        pool = WorkerPool(lambda: (2, 1), max_waiting=0)
        agent = Agent(ReadModel())
        async with pool.slot("busy"):
            with self.assertRaises(asyncio.QueueFull):
                await pool.map(agent.run, {"busy": "wait"})
            result = await pool.map(agent.run, {"free": "hello"})
            self.assertEqual(result["free"].text, "hello")
        self.assertFalse(pool._active or pool._waiting)


class ReadModel:
    async def complete(self, request):
        last = request.messages[-1]
        if last.role == "tool" or not request.tools:
            return Reply(last.text)
        return Reply(tool_calls=(ToolCall("id", "read", "{}"),))


class WorkerPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_wait_limit_preserves_eligible_keys_and_releases_waiters(self):
        with self.assertRaises(ValueError):
            WorkerPool(lambda: (2, 1), max_waiting=-1)
        pool = WorkerPool(lambda: (2, 1), max_waiting=1)

        async def work(key):
            async with pool.slot(key):
                return key

        async with pool.slot("busy"):
            queued = asyncio.create_task(work("busy"))
            await asyncio.sleep(0)
            with self.assertRaises(asyncio.QueueFull):
                await work("busy")
            self.assertEqual(await work("other"), "other")
            self.assertFalse(queued.done())
        self.assertEqual(await queued, "busy")
        self.assertFalse(pool._waiting or pool._active)

    async def test_shutdown_joins_already_stopping_children_once(self):
        from yawn_agent import cancel_and_join

        finishing = asyncio.Event()
        cleaned = []

        async def work():
            try:
                await asyncio.Event().wait()
            finally:
                finishing.set()
                await asyncio.sleep(0)
                cleaned.append(True)

        child = asyncio.create_task(work())
        await asyncio.sleep(0)
        child.cancel()
        await finishing.wait()
        await cancel_and_join([], pending=[child])
        self.assertEqual(cleaned, [True])
        self.assertTrue(child.cancelled())

    async def test_parent_clear_at_dispatch_stops_nested_child_only_in_old_scope(self):
        calls = []

        @tool
        def read():
            calls.append("read")
            return "data"

        session = SessionState()
        agent = Agent(ReadModel(), (read,))
        shared = SharedBudget(Budget())
        allowed = frozenset({"read"})
        event = ""

        def observe(item):
            nonlocal event
            event = item.kind
            if event == "tool" and interrupt == "tool":
                session.clear()

        async def current():
            if event == "permission" and interrupt == "permission":
                await asyncio.sleep(0)
                session.clear()
            return True

        for interrupt in ("permission", "tool", ""):
            parent = AgentRun(
                agent, session, current=current, shared=shared, on_event=observe
            )
            child = parent.child(agent, allowed_tools=allowed)
            worker = child.child(agent, allowed_tools=allowed)
            result = await worker.run("request")
            self.assertEqual(result.reason, "revoked" if interrupt else "stop")
            self.assertEqual(calls, [] if interrupt else ["read"])

    async def test_rechecks_limits_and_skips_only_saturated_keys(self):
        limits = 2, 1
        pool = WorkerPool(lambda: limits)
        started = []

        async def work(key, label):
            async with pool.slot(key):
                started.append(label)

        async with pool.slot("a"):
            first = asyncio.create_task(work("a", 1))
            second = asyncio.create_task(work("a", 2))
            await asyncio.sleep(0)
            async with pool.slot("b"):
                self.assertEqual(started, [])
                limits = 1, 2
            await asyncio.sleep(0)
            self.assertEqual(started, [])
        await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(started, [1, 2])

    async def test_cancellation_while_queued_and_after_reservation(self):
        pool = WorkerPool(lambda: (1, 1))

        async def work():
            async with pool.slot("a"):
                self.fail("cancelled worker ran")

        async with pool.slot("a"):
            cancelled = asyncio.create_task(work())
            selected = asyncio.create_task(work())
            await asyncio.sleep(0)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
        selected.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await selected

        async def next_job():
            async with pool.slot("a"):
                return True

        self.assertTrue(await asyncio.wait_for(next_job(), 1))

    async def test_repeated_cancellation_during_member_cleanup(self):
        ready, closing, release, done = [asyncio.Event() for _ in range(4)]

        async def work(name):
            try:
                ready.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await release.wait()
                done.set()

        task = asyncio.create_task(
            run_team(
                lambda: (["job"], False),
                work,
                lambda _: True,
                current=AsyncMock(return_value=True),
            )
        )
        await ready.wait()
        task.cancel()
        await closing.wait()
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(done.is_set())

    async def test_approved_partial_results_survive_peer_error_or_cancellation(self):
        await self.check_peer_failure(LookupError)
        await self.check_peer_failure(asyncio.CancelledError)

    async def check_peer_failure(self, failure):
        pool = WorkerPool(lambda: (1, 1))
        started, closed = asyncio.Event(), asyncio.Event()
        completed = []

        async def work(name):
            if name == "slow":
                async with pool.slot("owner"):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        closed.set()
            await started.wait()
            if name == "failed":
                raise failure
            return name

        def settle(results):
            completed.extend(results)
            return True

        with self.assertRaises(failure):
            await run_team(
                lambda: (["slow", "failed", "success"], False),
                work,
                settle,
                current=AsyncMock(return_value=True),
            )
        self.assertEqual(completed, ["success"])
        self.assertTrue(closed.is_set())

        async def next_job():
            async with pool.slot("owner"):
                return True

        self.assertTrue(await asyncio.wait_for(next_job(), 1))

    async def test_waiting_member_releases_single_slot_before_resuming(self):
        @tool
        def read():
            return "approved excerpt"

        agent = Agent(ReadModel(), (read,))
        shared = SharedBudget(Budget(rounds=3, tool_calls=1))
        leader = AgentRun(
            agent, shared=shared, review=lambda _: Wait("confirm", "Read?", "v1")
        )
        allowed = frozenset({"read"})
        pool = WorkerPool(lambda: (1, 1))
        deps = {"research": (), "write": ("research",)}
        completed = {}
        started = []
        checkpoint = None

        def claim():
            return ready_tasks(deps, completed=completed.keys()), len(completed) == len(
                deps
            )

        async def work(name):
            nonlocal checkpoint
            async with pool.slot("owner"):
                started.append(name)
                if name == "write":
                    writer = leader.child(agent)
                    with self.assertRaises(ValueError):
                        writer.child(agent, allowed_tools=allowed)
                    return name, await writer.run(completed["research"])
                worker = leader.child(
                    agent, allowed_tools=allowed, checkpoint=checkpoint
                )
                if checkpoint:
                    return name, await worker.resume({checkpoint.waiting[0].id: True})
                result = await worker.run("research")
                checkpoint = worker.session.checkpoint
                return name, result

        def settle(results):
            for name, result in results:
                if result.reason == "waiting":
                    return False
                self.assertEqual(result.reason, "stop")
                completed[name] = result.text
            return True

        async def parent():
            # Only running members hold capacity. The supervisor waits outside.
            return await run_team(
                claim, work, settle, current=AsyncMock(return_value=True)
            )

        self.assertFalse(await asyncio.wait_for(parent(), 1))
        self.assertEqual(started, ["research"])
        self.assertEqual((shared.rounds, shared.calls), (1, 0))
        self.assertTrue(await asyncio.wait_for(parent(), 1))
        self.assertEqual(started, ["research", "research", "write"])
        self.assertEqual(completed["write"], "approved excerpt")
        self.assertEqual((shared.rounds, shared.calls), (3, 1))


class Members(unittest.IsolatedAsyncioTestCase):
    async def test_revalidate_versioned_views_and_restore_only_accepted_seats(self):
        versions = {"A": 1, "B": 1, "C": 2}
        seen, accepted = [], {}

        class Reader:
            async def complete(self, request):
                rows = [m.text for m in request.messages]
                seen.append(rows)
                if rows[-1] == "A-private-v1":
                    versions["A"] += 1
                    return Reply("obsolete")
                return Reply("ok")

        agent = Agent(Reader())
        team = SessionGroup({i: agent.session(scope=i) for i in "AB"})

        async def decide():
            supplied = versions.copy()

            def accept(key, result):
                if versions[key] != supplied[key]:
                    return False
                accepted.update(team.snapshot(only=[key]))

            return await team.collect(
                {i: "decide" for i in team if i not in accepted},
                context=lambda i: (Message("user", f"{i}-private-v{supplied[i]}"),),
                on_result=accept,
            )

        first = await decide()
        self.assertEqual((first["A"].reason, first["B"].reason), ("rejected", "stop"))
        self.assertEqual(set(accepted), {"B"})
        team = SessionGroup(
            {i: agent.session(scope=i, snapshot=accepted.get(i)) for i in "AB"}
        )
        team.join("C", agent.session(scope="C"))
        self.assertEqual(set(await decide()), {"A", "C"})
        self.assertCountEqual(
            seen,
            [
                ["decide", view]
                for view in (
                    "A-private-v1",
                    "B-private-v1",
                    "A-private-v2",
                    "C-private-v2",
                )
            ],
        )
        self.assertEqual(accepted, team.snapshot())
        self.assertNotIn("private", str(accepted))
        self.assertNotIn("obsolete", str(accepted))

    async def test_collect_deadline_precedes_write_and_new_approval(self):
        from time import sleep

        effects = []

        def save():
            effects.append(1)
            return "done"

        for require_approval in (False, True):

            def review(_, hold=require_approval):
                sleep(0.06)
                return Wait("confirm", "ok?", "v1") if hold else None

            model = AsyncMock()
            model.complete.side_effect = [
                Reply(tool_calls=(ToolCall("w", "save", "{}"),), tokens=2),
                Reply("done"),
            ]
            session = Agent(model, [tool(save, writes=True)]).session(review=review)
            result = (
                await SessionGroup({"a": session}).collect({"a": "go"}, timeout=0.03)
            )["a"]
            self.assertEqual((result.reason, result.tokens), ("timeout", 2))
            self.assertFalse(effects or result.dispatched or session.checkpoint)

    async def test_timely_team_approval_resumes_under_original_limits(self):
        def save():
            return "ok"

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=(ToolCall("w", "save", "{}"),)),
            Reply("done"),
        ]
        session = Agent(model, [tool(save, writes=True)]).session(
            review=lambda _: Wait("confirm", "ok?", "v1")
        )
        result = (await SessionGroup({"a": session}).collect({"a": "go"}, timeout=2))[
            "a"
        ]
        (pending,) = result.waiting
        answer = await session.resume({pending.id: True})
        self.assertEqual((answer.text, answer.dispatched), ("done", 1))

    async def test_late_true_cannot_authorize_a_decision_after_cancellation(self):
        async def check(with_callback):
            ended = asyncio.Event()
            late = []
            seen = []

            async def current():
                if ended.is_set() and not late:
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        late.append(True)
                return True

            model = AsyncMock()
            model.complete.return_value = Reply("private", tokens=2)
            session = Agent(model).session(
                scope="a",
                current=current,
                on_event=lambda e: ended.set() if e.kind == "end" else None,
            )
            team = SessionGroup({"a": session})
            replies = await team.collect(
                {"a": "decision"},
                timeout=0.1,
                on_result=(lambda _, r: seen.append(r.text)) if with_callback else None,
            )
            result = replies["a"]
            self.assertEqual(late, [True])
            self.assertEqual(
                (result.reason, result.phase), ("timeout", "authorization")
            )
            self.assertEqual((result.tokens, result.rounds), (2, 1))
            self.assertFalse(result.text or result.committed or session.messages)
            self.assertEqual(seen, [""] if with_callback else [])

        await check(True)
        await check(False)

    async def test_timeout_after_inference_keeps_cost_without_replaying_a_draft(self):
        async def check(callback):
            ended = False
            blocked = True

            def event(e):
                nonlocal ended
                ended |= e.kind == "end"

            async def current():
                if ended and blocked:
                    await asyncio.Event().wait()
                return True

            model = AsyncMock()
            model.complete.return_value = Reply(
                "private", tokens=2, input_tokens=1, output_tokens=1, attempts=1
            )
            account = SharedBudget(Budget(tokens=12))
            session = Agent(model).session(
                scope="a", current=current, on_event=event, shared=account
            )
            team = SessionGroup({"a": session})
            result = (
                await team.collect({"a": "decide"}, timeout=0.1, on_result=callback)
            )["a"]
            self.assertEqual((result.reason, result.text), ("timeout", ""))
            self.assertEqual(result.phase, "authorization")
            self.assertTrue(result.task_id)
            self.assertFalse(result.committed)
            self.assertEqual((result.tokens, result.rounds), (2, 1))
            self.assertEqual(
                (result.attempts, result.input_tokens, result.output_tokens), (1, 1, 1)
            )
            self.assertEqual((account.tokens, account.rounds), (2, 1))
            self.assertEqual(team.snapshot()["a"]["messages"], [])
            blocked = False
            fresh = (await team.collect({"a": "decide"}))["a"]
            self.assertTrue(fresh.committed)
            self.assertEqual(
                [m.text for m in model.complete.await_args.args[0].messages],
                ["decide"],
            )

        await check(None)
        await check(lambda *_: None)

    async def test_rejected_suffix_does_not_recount_unlimited_history(self):
        session = Agent(ReadModel(), window=ContextWindow(24)).session(scope="a")
        team = SessionGroup({"a": session})
        session.messages.extend(
            [Message("user", "old"), Message("assistant", "ok")] * 100
        )
        await session.run("seed")
        before = session.messages.copy()
        with patch("yawn_agent.context._chars", wraps=_chars) as count:
            for prompt in ("first", "second"):
                result = await team.collect({"a": prompt}, on_result=lambda *_: False)
                self.assertEqual(result["a"].reason, "rejected")
                self.assertEqual(session.messages, before)
            accepted = await team.collect({"a": "next"})
        self.assertEqual(accepted["a"].text, "next")
        self.assertLess(count.call_count, 40)

    async def test_commit_abort_and_rejection_restore_evicted_history(self):
        async def check(limit):
            session = Agent(ReadModel()).session(scope="a", history_chars=limit)
            team = SessionGroup({"a": session})
            await session.run("old")
            before = team.snapshot()

            def abort(name, result):
                self.assertFalse(result.committed)
                view = team.snapshot(only=[name])[name]["messages"]
                self.assertEqual(view[-1]["text"], "new")
                raise LookupError

            with self.assertRaises(LookupError):
                await team.collect({"a": "new"}, on_result=abort)
            self.assertEqual(team.snapshot(), before)
            rejected = (await team.collect({"a": "new"}, on_result=lambda *_: False))[
                "a"
            ]
            self.assertEqual((rejected.reason, rejected.text), ("rejected", ""))
            self.assertFalse(rejected.committed)
            self.assertEqual(team.snapshot(), before)
            self.assertTrue((await team.collect({"a": "new"}))["a"].committed)

        await check(None)
        await check(8)

    async def test_pending_member_cannot_be_reused_or_change_recipient(self):
        ended = asyncio.Event()
        entered = asyncio.Event()

        async def current():
            if ended.is_set() and not entered.is_set():
                entered.set()
                await asyncio.Event().wait()
            return True

        agent = Agent(ReadModel())
        session = agent.session(
            scope="old",
            current=current,
            on_event=lambda e: ended.set() if e.kind == "end" else None,
        )
        team = SessionGroup({"a": session})
        task = asyncio.create_task(team.collect({"a": "private"}))
        await asyncio.wait_for(entered.wait(), 1)
        with self.assertRaises(RuntimeError):
            await session.run("other")
        with self.assertRaises(RuntimeError):
            await team.tell("update")
        with self.assertRaises(RuntimeError):
            session.snapshot()
        team.leave("a")
        team.join("a", agent.session(scope="fresh"))
        old = (await asyncio.wait_for(task, 1))["a"]
        self.assertEqual((old.reason, old.rounds, old.text), ("revoked", 1, ""))
        self.assertFalse(old.committed or session.messages or team["a"].messages)
        self.assertEqual((await team.collect({"a": "new"}))["a"].text, "new")

    async def test_departure_releases_waiter_without_waiting_for_the_pool(self):
        pool = WorkerPool(lambda: (1, 1), max_waiting=1)
        agent = Agent(ReadModel())
        team = SessionGroup({k: agent.session() for k in "AB"}, pool=pool)
        async with pool.slot("other"):
            task = asyncio.create_task(team.collect({"A": "private"}))
            for _ in range(10):
                if pool._waiting:
                    break
                await asyncio.sleep(0)
            self.assertEqual(len(pool._waiting), 1)
            self.assertEqual(
                (await team.collect({"B": "try"}))["B"].reason, "queue_full"
            )
            team.leave("A")
            self.assertEqual((await asyncio.wait_for(task, 1))["A"].reason, "revoked")
            self.assertFalse(pool._waiting)

    async def test_rejected_result_with_confirmed_write_retains_recovery(self):
        effects = []

        def read():
            effects.append("write")
            return "private receipt"

        agent = Agent(ReadModel(), [tool(read, writes=True, version="1")])
        session = agent.session(scope="a")
        team = SessionGroup({"a": session})

        def reject(key, result):
            self.assertEqual(result.writes[-1].status, "success")
            self.assertFalse(team.snapshot(only=[key])[key]["pending"])
            return False

        hidden = (await team.collect({"a": "execute"}, on_result=reject))["a"]
        self.assertEqual((hidden.reason, hidden.dispatched), ("rejected", 1))
        self.assertFalse(hidden.writes or hidden.text or session.messages)
        self.assertTrue(session.checkpoint)
        self.assertEqual(session.checkpoint.writes[-1].status, "success")
        self.assertEqual(session.checkpoint.history[-1].role, "tool")
        with self.assertRaises(RuntimeError):
            await team.collect({"a": "execute"})
        self.assertTrue((await session.resume(inference_only=True)).committed)
        self.assertEqual(effects, ["write"])

    async def test_departure_before_or_during_acceptance_hides_write_payload(self):
        async def check(action):
            valid = True

            def read():
                return "private receipt"

            def observe(event):
                nonlocal valid
                if event.kind == "end" and action == "guard":
                    valid = False

            async def current():
                return valid

            agent = Agent(ReadModel(), [tool(read, writes=True)])
            session = agent.session(scope="a", current=current, on_event=observe)
            team = SessionGroup({"a": session})
            await team.tell("private notice")

            def settle(key, result):
                if action == "leave":
                    team.leave(key)
                elif action == "clear":
                    session.clear()
                else:
                    self.assertEqual(result.reason, "revoked")
                return False

            result = (await team.collect({"a": "private"}, on_result=settle))["a"]
            self.assertEqual((result.reason, result.dispatched), ("revoked", 1))
            self.assertFalse(result.writes or result.text or session.messages)
            state = session.checkpoint
            self.assertTrue(state.reconciliation_only)
            self.assertFalse(state.history or state.writes[0].call.name)
            self.assertEqual(state.writes[0].status, "success")

        for action in ("guard", "leave", "clear"):
            await check(action)

    async def test_scoped_delivery_and_partial_failure(self):
        seen, events, settled = {}, [], []
        allowed = True

        async def current():
            return allowed

        class Peer:
            async def complete(self, request):
                view = [m.text for m in request.messages]
                seen[view[-1]] = view
                if view[-1] == "B":
                    raise ModelError("PRIVATE-error")
                if view[-1] == "C":
                    await asyncio.Event().wait()
                return Reply("PRIVATE-vote")

        agent = Agent(Peer())
        sessions = {
            k: agent.session(scope=k, current=current, on_event=events.append)
            for k in "ABC"
        }
        with self.assertRaises(ValueError):
            SessionGroup({"a": sessions["A"], "b": sessions["A"]})
        team = SessionGroup(sessions)
        with self.assertRaises(TypeError):
            await team.tell("private", to="AB")
        await team.tell("public")
        await team.tell("pair", to=["A", "B"])
        await team.tell("PRIVATE-check", to=["A"])
        result = await team.collect(
            {k: k for k in "CAB"}, timeout=0.1, on_result=lambda k, r: settled.append(k)
        )
        self.assertEqual(list(result), list("CAB"))
        self.assertEqual(
            [r.reason for r in result.values()], ["timeout", "stop", "unavailable"]
        )
        self.assertCountEqual(settled, "CAB")
        self.assertEqual(seen["B"], ["public", "pair", "B"])
        self.assertEqual(seen["C"], ["public", "C"])
        self.assertNotIn("PRIVATE", repr((result, events)))
        self.assertTrue(all(not e.text for e in events))
        self.assertTrue(all(s._running is None for s in sessions.values()))
        team.leave("C")
        with self.assertRaises(KeyError):
            await team.tell("not delivered", to=["A", "C"])
        allowed = False
        with self.assertRaises(ModelError):
            await team.tell("revoked")
        self.assertEqual(sessions["A"].messages[-1].text, "PRIVATE-vote")

    async def test_leave_while_queued_and_cancel_drain(self):
        ready = asyncio.Event()
        model = AsyncMock()

        async def wait(req):
            ready.set()
            await asyncio.Event().wait()

        model.complete.side_effect = wait
        pool = WorkerPool(lambda: (1, 1))
        sessions = {k: Agent(model).session() for k in "ABC"}
        team = SessionGroup(sessions, pool=pool)
        task = asyncio.create_task(team.collect({"A": "a", "B": "b"}))
        await ready.wait()
        team.leave("B")
        team.leave("A")
        results = await task
        self.assertEqual([r.reason for r in results.values()], ["revoked", "revoked"])
        model.complete.assert_awaited_once()
        ready.clear()
        task = asyncio.create_task(team.collect({"C": "c"}))
        await ready.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(sessions["C"].messages)
        self.assertIsNone(sessions["C"]._running)

    async def test_queued_seat_cannot_be_overtaken_via_session_or_another_team(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def complete(request):
            seen.append(request.messages[-1].text)
            entered.set()
            await release.wait()
            return Reply("ok")

        model = AsyncMock()
        model.complete.side_effect = complete
        sessions = {k: Agent(model).session(scope=k) for k in "AB"}
        team = SessionGroup(sessions, pool=WorkerPool(lambda: (1, 1)))
        other = SessionGroup(sessions)
        task = asyncio.create_task(team.collect({"A": "slow", "B": "first"}))
        await entered.wait()
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(team["B"].run("second"), 0.2)
        with self.assertRaises(RuntimeError):
            await other.collect({"B": "second"})
        with self.assertRaises(RuntimeError):
            team["B"].snapshot()
        release.set()
        await task
        await other.collect({"B": "second"})
        self.assertEqual(seen, ["slow", "first", "second"])

    async def test_bounded_broadcast_keeps_latest_and_refuses_oversized_before_publish(
        self,
    ):
        agent = Agent(ReadModel())
        team = SessionGroup({"A": agent.session(), "B": agent.session(history_chars=8)})
        await team.tell("one note")
        await team.tell("new note")
        with self.assertRaises(ValueError):
            await team.tell("much too long")
        self.assertEqual([m.text for m in team["B"].messages], ["new note"])
        self.assertEqual(len(team["A"].messages), 2)

    async def test_stopped_write_survives_member_revocation_at_delivery(self):
        allowed = True

        @tool(writes=True)
        def save():
            return ToolOutput("ok", stop=True)

        async def current():
            return allowed

        def observe(e):
            nonlocal allowed
            if e.kind == "end":
                allowed = False

        model = AsyncMock()
        model.complete.return_value = Reply(tool_calls=(ToolCall("w", "save", "{}"),))
        session = Agent(model, [save]).session(current=current, on_event=observe)
        result = (await SessionGroup({"A": session}).collect({"A": "go"}))["A"]
        self.assertEqual((result.reason, result.writes), ("revoked", ()))
        assert session.checkpoint
        self.assertEqual(session.checkpoint.writes[0].status, "success")
        self.assertTrue(session.checkpoint.writes[0].id)

    async def test_access_ends_before_delivery_and_notice_history_is_bounded(self):
        allowed = True

        async def current():
            return allowed

        def event(e):
            nonlocal allowed
            if e.kind == "end":
                allowed = False

        model = AsyncMock()
        model.complete.return_value = Reply("private")
        session = Agent(model).session(history_chars=8, current=current, on_event=event)
        team = SessionGroup({"a": session})
        for _ in range(10):
            await team.tell("one note")
        self.assertLessEqual(sum(len(m.text) for m in session.messages), 8)
        observed = []
        results = await team.collect(
            {"a": "go"}, on_result=lambda k, r: observed.append(r)
        )
        self.assertEqual(results["a"].reason, "revoked")
        self.assertEqual(observed[0].text, "")

    async def test_inflight_broadcast_and_explicit_delivery(self):
        entered, release = asyncio.Event(), asyncio.Event()

        class Listener:
            async def complete(self, request):
                if request.messages[-1].text == "ask":
                    entered.set()
                    await release.wait()
                    return Reply("obsolete")
                assert receipts["seat"].status == "in_context"
                return Reply(request.messages[-1].text)

        def commit(key, result):
            self.assertEqual(result.text, "update")
            self.assertEqual(receipts[key].status, "processed")
            self.assertFalse(receipts[key].delivered)
            self.assertEqual(set(team.snapshot(only=[key])), {key})
            return True

        agent = Agent(Listener())
        team = SessionGroup({k: agent.session(scope=k) for k in ["idle", "seat"]})
        task = asyncio.create_task(team.collect({"seat": "ask"}, on_result=commit))
        await entered.wait()
        with self.assertRaises(RuntimeError):
            team.snapshot()
        with self.assertRaises(RuntimeError):
            await team.collect({"seat": "conflict", "idle": "unexpected"})
        receipts = await team.tell("update")
        self.assertEqual(list(receipts), ["seat"])
        self.assertEqual(receipts["seat"].status, "pending")
        self.assertEqual([m.text for m in team["idle"].messages], ["update"])
        release.set()
        self.assertEqual((await task)["seat"].text, "update")
        self.assertTrue(receipts["seat"].delivered)
        self.assertEqual(
            [m.text for m in team["seat"].messages], ["ask", "update", "update"]
        )

    async def test_broadcast_backpressure_precedes_idle_commit(self):
        entered = asyncio.Event()
        model = AsyncMock()

        async def wait(request):
            entered.set()
            await asyncio.Event().wait()

        model.complete.side_effect = wait
        team = SessionGroup({k: Agent(model).session() for k in ["idle", "active"]})
        task = asyncio.create_task(team.collect({"active": "ask"}))
        await entered.wait()
        receipts = await team.tell("queued", to=["active"])
        for _ in range(31):
            await team.tell("queued", to=["active"])
        with self.assertRaises(asyncio.QueueFull):
            await team.tell("blocked")
        self.assertFalse(team["idle"].messages)
        team.leave("active")
        self.assertEqual((await task)["active"].reason, "revoked")
        self.assertEqual(await receipts["active"].wait(), "unconsumed")
        self.assertFalse(receipts["active"].delivered)

    async def test_queued_rejoin_and_bounded_fanout(self):
        pool = WorkerPool(lambda: (2, 1))
        ready, release = asyncio.Event(), asyncio.Event()
        seen = []

        class Peer:
            async def complete(self, request):
                text = request.messages[-1].text
                seen.append(text)
                ready.set()
                await release.wait()
                return Reply(text)

        agent = Agent(Peer())
        team = SessionGroup(
            {k: agent.session(scope=str(k)) for k in range(40)}, pool=pool
        )
        baseline = len(asyncio.all_tasks())
        task = asyncio.create_task(team.collect({i: str(i) for i in team}))
        await ready.wait()
        self.assertLessEqual(len(asyncio.all_tasks()) - baseline, 3)
        queued = team[39]
        team.leave(39)
        team.join(39, queued)
        team.leave(38)
        team.join(38, agent.session(scope="replacement"))
        with self.assertRaises(ValueError):
            team.join(40, queued)
        release.set()
        results = await task
        self.assertEqual(list(results), list(range(40)))
        for k in (38, 39):
            self.assertEqual(results[k].reason, "revoked")
            self.assertNotIn(str(k), seen)
            self.assertFalse(team[k].messages)
        self.assertEqual((await team.collect({39: "new"}))[39].text, "new")
        self.assertFalse(pool._waiting or pool._active)

    async def test_leave_while_a_peers_result_is_being_rechecked(self):
        committed = []

        async def current():
            if len(committed) == 2 and "first" in team:
                team.leave("first")
            return True

        agent = Agent(ReadModel())
        team = SessionGroup(
            {"first": agent.session(), "last": agent.session(current=current)}
        )
        results = await team.collect(
            {"first": "private", "last": "normal"},
            on_result=lambda k, r: committed.append((k, r.text)),
        )
        self.assertEqual(committed, [("first", "private"), ("last", "normal")])
        self.assertEqual(results["first"].reason, "revoked")
        self.assertFalse(results["first"].text)

    async def test_timeout_includes_admission_without_reentering_slow_guard(self):
        async def current():
            return await asyncio.Event().wait()

        pool = WorkerPool(lambda: (1, 1))
        model = AsyncMock()
        team = SessionGroup(
            {k: Agent(model).session(current=current) for k in "AB"}, pool=pool
        )
        results = await asyncio.wait_for(
            team.collect({"A": "a", "B": "b"}, timeout=0.1), 1
        )
        self.assertEqual([r.reason for r in results.values()], ["timeout", "timeout"])
        self.assertFalse(pool._active or pool._waiting)
        model.complete.assert_not_called()

    async def test_one_restored_account_per_identity_and_tightened_limits(self):
        account = SharedBudget(Budget(rounds=2))
        agent = Agent(ReadModel())
        team = SessionGroup({k: agent.session(scope=k, shared=account) for k in "AB"})
        await team.tell("private", to=["A"])
        await team.collect({"B": "one"})
        usage, saved = account.snapshot(), team.snapshot()

        def restore():
            return SharedBudget.restore(usage, limit=Budget(rounds=10))

        with self.assertRaises(ValueError):
            SessionGroup(
                {
                    k: agent.session(scope=k, snapshot=s, shared=restore())
                    for k, s in saved.items()
                }
            )
        restored = restore()
        fresh = SessionGroup(
            {
                k: agent.session(scope=k, snapshot=s, shared=restored)
                for k, s in saved.items()
            }
        )
        with self.assertRaises(ValueError):
            fresh.join("C", agent.session(shared=restore()))
        self.assertEqual(fresh.snapshot(), saved)
        results = await fresh.collect({"A": "two", "B": "three"})
        self.assertCountEqual([r.reason for r in results.values()], ["stop", "budget"])
        self.assertEqual(restored.rounds, 2)
        self.assertNotIn("private", str(fresh.snapshot(only=["B"])))

    async def test_post_run_authorization_is_bounded_and_late_leave_is_local(self):
        done = False

        def observe(event):
            nonlocal done
            if event.kind == "end":
                done = True

        async def current():
            if done:
                await asyncio.Event().wait()
            return True

        agent = Agent(ReadModel())
        team = SessionGroup(
            {
                "slow": agent.session(current=current, on_event=observe),
                "left": agent.session(),
                "ok": agent.session(),
            }
        )
        seen = {}

        def delivered(name, result):
            seen[name] = result.text
            if name == "left":
                team.leave(name)
            return True

        results = await asyncio.wait_for(
            team.collect(
                {"slow": "private", "left": "done", "ok": "accepted"},
                timeout=0.1,
                on_result=delivered,
            ),
            1,
        )
        self.assertEqual(seen, {"slow": "", "left": "done", "ok": "accepted"})
        self.assertEqual(
            [r.reason for r in results.values()], ["timeout", "revoked", "stop"]
        )

    async def test_aggregate_recheck_has_a_shared_deadline(self):
        committed = []

        async def current():
            if len(committed) == 2:
                await asyncio.Event().wait()
            return True

        agent = Agent(ReadModel())
        team = SessionGroup(
            {"slow": agent.session(current=current), "ok": agent.session()}
        )
        results = await asyncio.wait_for(
            team.collect(
                {"slow": "private", "ok": "public"},
                timeout=0.1,
                on_result=lambda name, result: committed.append(name),
            ),
            1,
        )
        self.assertCountEqual(committed, ["slow", "ok"])
        self.assertEqual(results["slow"].reason, "timeout")
        self.assertFalse(results["slow"].text)
        self.assertTrue(results["slow"].committed)
        self.assertEqual(results["slow"].rounds, 1)
        self.assertEqual(team["slow"].messages[-1].text, "private")
        self.assertEqual(results["ok"].text, "public")

    async def test_limit_increase_prioritizes_waiters_over_new_arrivals(self):
        limits = (1, 1)
        pool = WorkerPool(lambda: limits, max_waiting=2)
        entered = []

        async def enter(label):
            async with pool.slot("same"):
                entered.append(label)

        async with pool.slot("same"):
            queued = [asyncio.create_task(enter(i)) for i in range(2)]
            await asyncio.sleep(0)
            limits = (3, 3)
            await enter(2)
            await asyncio.gather(*queued)
        self.assertEqual(entered, [0, 1, 2])
        self.assertFalse(pool._active or pool._waiting)

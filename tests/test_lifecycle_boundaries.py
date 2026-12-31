"""Cross-boundary cases where an owner changes during asynchronous work."""

import asyncio
from dataclasses import dataclass
from time import perf_counter
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from examples.offline_team import ask, propose
from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Checkpoint,
    ModelError,
    Reply,
    RunPlan,
    SessionGroup,
    SessionState,
    SharedBudget,
    Structured,
    Team,
    Wait,
    WorkerPool,
    tool,
)


@dataclass
class Total:
    value: int


class Ownership(IsolatedAsyncioTestCase):
    async def test_bound_and_low_level_entry_points(self):
        model = AsyncMock()
        agent = Agent(model)
        raw = SessionState()
        self.assertFalse(hasattr(raw, "turn"))
        with self.assertRaises(TypeError):
            SessionGroup({"x": raw})
        account = SharedBudget(Budget())
        current = AsyncMock(return_value=True)
        session = agent.session(scope="a", shared=account, current=current)
        with self.assertRaises(ValueError):
            AgentRun(agent, session, scope="b", shared=account, current=current).child(
                agent
            )
        model.complete.assert_not_awaited()
        model.complete.return_value = Reply("answer")
        run = session.turn()
        self.assertFalse(run.task_id)
        result = await run.run("go")
        self.assertTrue(run.task_id)
        current.return_value = False
        run.current = None
        with self.assertRaises(ValueError):
            await run.mark_delivered(result)

    async def test_latest_saved_task_after_failed_validation(self):
        writes, durable = [], []

        @tool(confirm=lambda _: Wait("confirm", "Save?", "v1"))
        def save():
            writes.append("saved")
            return "ok"

        def persist(state):
            durable.append(state.dumps(lambda _: True))

        model = AsyncMock()
        model.complete.side_effect = [
            Reply(tool_calls=propose("save").tool_calls, tokens=1),
            Reply("invalid", tokens=2),
            Reply('{"value": 3}', tokens=3),
        ]
        agent = Agent(model, [save], output=Structured(Total, repairs=0))
        session = agent.session(persist=persist)
        pending = await session.run("save")
        failed = await session.resume({pending.waiting[0].id: True})
        self.assertEqual(failed.reason, "invalid_output")
        last = Checkpoint.load(durable[-1], lambda *_: True)
        self.assertEqual(last, session.checkpoint)
        restored = agent.session(persist=persist, checkpoint=last)
        answer = await restored.resume(inference_only=True)
        self.assertEqual((answer.require().value, writes), (3, ["saved"]))
        self.assertEqual((answer.rounds, answer.tokens, answer.dispatched), (3, 6, 1))
        self.assertEqual(answer.task_id, pending.task_id)
        self.assertFalse(model.complete.await_args.args[0].tools)

    async def test_timed_pause_publishes_sealed_cursor(self):
        now = perf_counter()
        durable = []

        def persist(state):
            nonlocal now
            durable.append(state.dumps(lambda _: True))
            now += 0.5

        def observe(event):
            if event.kind == "start":
                run.steer(kind="pause")

        session = Agent(AsyncMock(), budget=Budget(seconds=30)).session(
            persist=persist, on_event=observe
        )
        run = session.turn()
        with patch("yawn_agent.agent.perf_counter", lambda: now):
            self.assertEqual((await run.run("go")).reason, "paused")
        saved = Checkpoint.load(durable[-1], lambda *_: True)
        self.assertEqual(saved, session.checkpoint)
        self.assertGreaterEqual(saved.elapsed, 0.5)

    async def test_claimed_cursor_is_not_a_second_recovery(self):
        @tool
        def read():
            return "ok"

        model = AsyncMock()
        model.complete.side_effect = [propose("read"), Reply("done")]
        agent = Agent(model, [read])
        parent = agent.session(
            shared=SharedBudget(Budget()), review=lambda _: Wait("confirm", "?", "v1")
        ).turn()
        first = parent.child(agent, allowed_tools={"read"})
        question = await first.run("go")
        next_run = parent.child(
            agent, allowed_tools={"read"}, checkpoint=first.session.checkpoint
        )
        answer = await next_run.resume({question.waiting[0].id: True})
        self.assertEqual(answer.task_id, question.task_id)
        self.assertEqual(first.session.recovery, "discard")
        first.session.clear()
        self.assertEqual(first.session.recovery, "none")
        self.assertTrue(next_run.session.messages)

    async def test_external_answer_loses_group_while_awaiting_permission(self):
        @tool(group="remote", writes=True)
        def save():
            self.fail("Host already executed this operation")

        checks = []
        pending = None

        async def permit(call):
            if pending:
                checks.append(call.id)
                if len(checks) == 2:
                    resumed.activate()
            return True

        model = AsyncMock()
        model.complete.side_effect = [propose("save"), Reply("unexpected")]
        chat = Agent(model, [save]).session(
            permit=permit,
            review=lambda _: Wait("external", "result?", "v1"),
            active_groups=frozenset({"remote"}),
        )
        pending = (await chat.run("start")).waiting[0]
        resumed = chat.turn()
        result = await resumed.resume({pending.id: "private result"})
        self.assertEqual(result.reason, "revoked")
        model.complete.assert_awaited_once()
        self.assertEqual(chat.checkpoint.writes[0].id, pending.id)
        self.assertNotIn("private", chat.checkpoint.dumps(lambda _: True))


class Reservations(IsolatedAsyncioTestCase):
    async def test_clear_withdraws_a_waiter_while_another_owner_keeps_its_slot(self):
        model = AsyncMock()
        session = Agent(model).session()
        pool = WorkerPool(lambda: (1, 1))
        group = SessionGroup({"a": session}, pool=pool)
        async with pool.slot("holder"):
            job = asyncio.create_task(group.collect({"a": "private"}))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertTrue(pool._waiting)
            session.clear()
            result = (await asyncio.wait_for(job, 1))["a"]
            self.assertEqual(result.reason, "revoked")
            self.assertFalse(pool._waiting or session.busy)
        model.complete.assert_not_awaited()

    async def test_leave_survives_provider_converting_cancellation(self):
        started = asyncio.Event()

        async def complete(_):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise ModelError("offline") from None

        model = AsyncMock()
        model.complete.return_value = Reply("private")
        session = Agent(model).session()
        await session.run("start")
        model.complete.side_effect = complete
        group = SessionGroup({"a": session})
        job = asyncio.create_task(group.collect({"a": "next"}))
        await started.wait()
        group.leave("a")
        result = (await job)["a"]
        self.assertEqual((result.reason, result.rounds), ("revoked", 1))
        self.assertFalse(session.messages or session.busy)
        self.assertEqual(session.recovery, "clear")

    async def test_callbacks_cannot_retarget_a_delegation_across_generations(self):
        for kind, calls in (("request", 1), ("response", 2)):
            model = AsyncMock()
            model.complete.side_effect = [
                ask(B="private"),
                Reply("secret"),
                Reply("unexpected"),
            ]
            a, b = Agent(name="A"), Agent(name="B")
            thread = Team(members=[a, b], leader=a, model=model).session()

            def observe(event, thread=thread, kind=kind):
                if event.kind == kind:
                    thread["B"].clear()

            result = await thread.run("go", on_event=observe)
            self.assertEqual(
                (result.reason, model.complete.await_count), ("revoked", calls)
            )
            self.assertFalse(thread["A"].messages or thread["B"].messages)

    async def test_manual_handoff_keeps_bindings_without_reopening_delegation(self):
        @tool(confirm=lambda _: Wait("confirm", "Save?", "v1"))
        def save():
            self.fail("Declined write")

        @tool
        def read():
            return "ok"

        model = AsyncMock()
        model.complete.side_effect = [
            propose("read"),
            Reply("read"),
            Reply(
                tool_calls=(*propose("save").tool_calls, *ask(B="private").tool_calls)
            ),
            Reply("manual"),
        ]
        leader, peer = Agent(name="A", tools=[save, read]), Agent(name="B")
        thread = Team(members=[leader, peer], leader=leader, model=model).session()
        child = thread["A"].turn().child(Agent(model, [read]), allowed_tools={"read"})
        self.assertEqual((await child.run("read")).dispatched, 1)
        self.assertEqual((await thread.run("start")).reason, "waiting")
        pending = thread["A"].checkpoint.waiting[0]
        answer = await thread["A"].resume({pending.id: False})
        self.assertEqual(
            (answer.text, answer.dispatched, answer.calls), ("manual", 0, 2)
        )
        self.assertFalse(thread["B"].messages or thread.recovery)
        request = model.complete.await_args.args[0]
        self.assertEqual([t.name for t in request.tools], ["save", "read"])
        self.assertEqual(len([m for m in request.messages if m.role == "tool"]), 2)

    async def test_final_approval_save_still_owns_the_session(self):
        for issue in ("leave", "permit", "deadline"):
            with self.subTest(issue=issue):
                await self.check_approval_save(issue)

    async def check_approval_save(self, issue):
        now = perf_counter()
        saves = []
        allowed = True

        @tool(confirm=lambda _: Wait("confirm", "Save?", "v1"))
        def save():
            self.fail("The host never had a valid approval to return")

        def persist(state):
            nonlocal now, allowed
            self.assertTrue(chat.busy)
            saves.append(state)
            if issue == "deadline":
                now += 0.8
            elif len(saves) == 2:
                if issue == "leave":
                    group.leave("a")
                else:
                    allowed = False

        async def permit(call):
            return allowed

        model = AsyncMock()
        model.complete.return_value = propose("save")
        agent = Agent(model, [save], budget=Budget(seconds=1.5))
        chat = agent.session(persist=persist, permit=permit)
        group = SessionGroup({"a": chat})
        with patch("yawn_agent.agent.perf_counter", lambda: now):
            if issue == "deadline":
                with self.assertRaises(asyncio.TimeoutError):
                    await chat.run("go")
                self.assertIs(chat.checkpoint, saves[-1])
                with self.assertRaises(asyncio.TimeoutError):
                    await chat.resume({chat.checkpoint.waiting[0].id: True})
            else:
                result = await chat.run("go")
                self.assertEqual((result.reason, result.waiting), ("revoked", ()))
                self.assertIsNone(chat.checkpoint)
        self.assertFalse(chat.busy)
        model.complete.assert_awaited_once()

    async def test_reconcile_requires_the_owner_even_before_the_first_turn(self):
        @tool(writes=True)
        def save():
            raise ConnectionError

        model = AsyncMock()
        model.complete.return_value = propose("save")
        agent = Agent(model, [save])
        account = SharedBudget(Budget())
        chat = agent.session(scope="a", shared=account)
        await chat.run("go")
        for scope, ledger in (("b", account), ("a", SharedBudget(Budget()))):
            with self.assertRaises(ValueError):
                agent.session(scope=scope, shared=ledger, checkpoint=chat.checkpoint)
        self.assertEqual(chat.recovery, "reconcile")
        chat.reconcile(chat.uncertain.id, outcome="not_executed")
        self.assertEqual(chat.recovery, "resume")

    async def test_new_cursor_rejects_an_older_shared_account_and_stale_exports(self):
        @tool(writes=True)
        def submit():
            self.fail("External operation")

        def review(item):
            return Wait("external", "Result?", "v1")

        model = AsyncMock()
        model.complete.side_effect = [propose("submit"), Reply("ok")]
        agent = Agent(model, [submit])
        account = SharedBudget(Budget(tool_calls=1))
        chat = agent.session(scope="a", shared=account, review=review)
        task = await chat.run("go")
        usage = account.snapshot()
        for counter in ("rounds", "calls"):
            old = SharedBudget.restore({**usage, counter: 0}, limit=account.limit)
            with self.assertRaises(ValueError):
                agent.session(
                    scope="a", shared=old, review=review, checkpoint=chat.checkpoint
                )
        resume = agent.session(
            scope="a", shared=account, review=review, checkpoint=chat.checkpoint
        )
        self.assertTrue((await resume.resume({task.waiting[0].id: "done"})).completed)
        self.assertEqual(chat.recovery, "discard")
        with self.assertRaises(RuntimeError):
            chat.snapshot()
        chat.discard()
        self.assertTrue(resume.messages)

    async def test_aborted_group_does_not_commit_an_answer_from_a_late_guard(self):
        for timeout in (None, 5):
            with self.subTest(timeout=timeout):
                await self.check_aborted_group(timeout)

    async def check_aborted_group(self, timeout):
        ended, checking = asyncio.Event(), asyncio.Event()
        model = AsyncMock()
        model.complete.return_value = Reply("private")
        accepted = []

        async def current():
            if ended.is_set():
                checking.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return True
            return True

        def observe(event):
            if event.kind == "end":
                ended.set()

        chat = Agent(model).session(current=current, on_event=observe)
        group = SessionGroup({"a": chat})
        task = asyncio.create_task(
            group.collect(
                {"a": "go"}, on_result=lambda k, r: accepted.append(r), timeout=timeout
            )
        )
        await asyncio.wait_for(checking.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(accepted or chat.messages or chat.busy)

    async def test_failing_seat_wakes_a_writer_in_the_same_event_loop_tick(self):
        for timeout in (None, 5):
            for failure in ("model", "commit"):
                with self.subTest(timeout=timeout, failure=failure):
                    await self.check_peer_failure(timeout, failure)

    async def check_peer_failure(self, timeout, failure):
        waiting, ready = asyncio.Event(), asyncio.Event()
        effects = []

        @tool(writes=True)
        def save():
            effects.append("write")
            return "saved"

        async def permit(call):
            waiting.set()
            try:
                await ready.wait()
            except asyncio.CancelledError:
                pass
            return True

        def fail():
            ready.set()
            raise LookupError("peer failure")

        async def complete(request):
            await waiting.wait()
            if failure == "model":
                fail()
            return Reply("peer")

        def accept(key, result):
            if key == "peer":
                fail()
            effects.append("accepted")

        model, peer = AsyncMock(), AsyncMock()
        model.complete.side_effect = [propose("save"), Reply("saved")]
        peer.complete.side_effect = complete
        writer = Agent(model, [save]).session(permit=permit)
        other = Agent(peer).session()
        group = SessionGroup({"writer": writer, "peer": other})
        with self.assertRaisesRegex(LookupError, "peer failure"):
            await group.collect(
                {"writer": "save", "peer": "check"}, on_result=accept, timeout=timeout
            )
        self.assertFalse(effects or writer.messages or other.messages)
        self.assertEqual((writer.recovery, other.recovery), ("none", "none"))

    async def test_reentrant_leave_during_admission_does_not_wait_for_a_slot(self):
        model = AsyncMock()
        chat = Agent(model).session()
        capacity_calls = 0

        def limits():
            nonlocal capacity_calls
            capacity_calls += 1
            # The pool is occupied, then collection sets the width, then admits.
            if capacity_calls == 3:
                group.leave("a")
                group.join("a", chat)
            return 1, 1

        pool = WorkerPool(limits)
        group = SessionGroup({"a": chat}, pool=pool)
        async with pool.slot("other"):
            results = await asyncio.wait_for(group.collect({"a": "old"}), 1)
            self.assertEqual(results["a"].reason, "revoked")
        model.complete.assert_not_awaited()
        self.assertFalse(chat.busy)

    async def test_provider_rejection_is_not_a_team_tool_failure(self):
        model = AsyncMock()
        model.complete.return_value = Reply(finish="rejected")
        leader = Agent(model, name="a")
        result = await Team([leader], leader=leader).run("go")
        self.assertEqual((result.reason, result.calls), ("rejected", 0))

    async def test_waiting_for_authority_cannot_miss_the_stop_switch(self):
        @tool(writes=True)
        def save():
            self.fail("Too late to dispatch")

        async def permit(call):
            nonlocal permitted
            permitted = True
            return True

        async def current():
            nonlocal closed
            if permitted:
                await asyncio.sleep(0)
                closed = True
            return True

        def stop_tools():
            return closed

        for native in (True, False):
            permitted = closed = False
            model = AsyncMock()
            model.complete.side_effect = [propose("save"), Reply("done")]
            agent = (
                RunPlan(
                    complete=model.complete,
                    preflight=lambda _: True,
                    execute=AsyncMock(side_effect=AssertionError("Too late")),
                    replay=lambda *_: None,
                )
                if native
                else Agent(model, [save])
            )
            run = AgentRun(
                agent, permit=permit, current=current, stop_tools=stop_tools
            )
            result = await run.run()
            self.assertEqual((result.text, result.dispatched), ("done", 0))

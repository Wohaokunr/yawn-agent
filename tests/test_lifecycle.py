import unittest
from typing import Literal
from unittest.mock import AsyncMock

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Message,
    Reply,
    RunPlan,
    ToolCall,
    tool,
)


class Model:
    def __init__(self, *responses):
        self.requests = []
        self.responses = iter(responses)

    async def complete(self, request):
        self.requests.append(request)
        return next(self.responses)


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_latest_same_batch_write_is_retried_only_until_verified(self):
        from yawn_agent import ToolOutput

        effects, attempts = [], []
        for durable in (True, False):
            effects.clear()
            attempts[:] = [True, False, True]

            @tool(writes=True)
            def save():
                if not attempts.pop(0):
                    return ToolOutput("no effect", status="failed")
                effects.append(1)
                return "done"

            a, b, c, d = (ToolCall(k, "save", "{}") for k in "abcd")
            model = Model(
                Reply(tool_calls=(a, b)),
                Reply(tool_calls=(c,)),
                Reply(tool_calls=(d,)),
                Reply("done"),
            )
            session = Agent(model, [save]).session(
                persist=(lambda _: None) if durable else None
            )
            result = await session.run("save twice")
            self.assertEqual(
                [w.status for w in result.writes],
                ["success", "not_executed", "success"],
            )
            self.assertEqual(
                (result.dispatched, result.reused, effects), (3, 1, [1, 1])
            )

    async def test_preview_reuses_whole_batch_schema_and_preserves_intent(self):
        @tool
        def count(n: int):
            raise AssertionError

        calls = (
            ToolCall("a", "count", '{"n":2}'),
            ToolCall("b", "count", '{"n":false}'),
        )
        reply = Reply(tool_calls=calls, tokens=4)
        agent = Agent(Model(reply, reply), (count,))
        permit = AsyncMock()
        dry = await AgentRun(agent, permit=permit, dry_run=True).run()
        live = await AgentRun(agent, permit=permit).run()
        self.assertEqual((dry.reason, live.reason), ("invalid_calls", "invalid_calls"))
        self.assertEqual(dry.planned, calls)
        self.assertEqual(
            [c.reason for c in dry.checks], ["batch_rejected", "invalid_args"]
        )
        self.assertEqual((dry.checks[1].schema, dry.tokens), ("invalid", 4))
        permit.assert_not_called()

    async def test_normalized_values_are_dispatched_once(self):
        call = ToolCall("id", "load", '{"n":"1"}')
        seen = []

        def normalize(item) -> dict[str, object]:
            seen.append(item.arguments)
            return {"n": int(item.arguments["n"])}

        async def execute(item):
            from yawn_agent import ToolOutput

            self.assertEqual(
                (item.raw_arguments, item.arguments), ({"n": "1"}, {"n": 1})
            )
            return ToolOutput("ok")

        model = Model(
            Reply(tool_calls=(call,)), Reply(tool_calls=(call,)), Reply("done")
        )
        plan = RunPlan(
            complete=model.complete,
            preflight=normalize,
            execute=execute,
            replay=lambda *_: None,
        )
        preview = await AgentRun(plan, dry_run=True).run()
        self.assertEqual(preview.checks[0].permission, "unchecked")
        self.assertEqual(preview.checks[0].arguments, {"n": 1})
        self.assertTrue(preview.checks[0].ready)
        self.assertEqual((await AgentRun(plan).run()).text, "done")
        self.assertEqual(len(seen), 2)

    async def test_discovery_and_projection(self):
        def read(path: Literal["a", "b"], size: int = 1):
            """Read a workspace file."""
            return path * size

        definition = tool(read, group="files").restrict(path=["a"])
        with self.assertRaises(ValueError):
            definition.restrict(path=["b"])
        request = Reply(tool_calls=(ToolCall("id", "read", '{"path":"a"}'),), tokens=2)
        model = Model(request, request, Reply("ok", tokens=3))
        agent = Agent(
            model,
            (definition,),
            Budget(tokens=10, max_output_tokens=4),
            instructions="rules",
            context=AsyncMock(return_value=(Message("user", "context"),)),
            project=lambda item, result: "public " + result.content,
        )
        run = AgentRun(agent)
        self.assertEqual(run.discover("files"), (definition.spec,))
        self.assertEqual((await run.run()).reason, "invalid_calls")
        result = await AgentRun(agent, active_groups=frozenset({"files"})).run("read")
        self.assertEqual((result.text, result.tokens), ("ok", 5))
        last = model.requests[-1]
        self.assertEqual(last.max_output_tokens, 4)
        self.assertEqual(
            [m.text for m in last.messages],
            ["rules", "read", "", "public a", "context"],
        )
        self.assertEqual(last.tools[0].parameters["required"], ["path"])
        self.assertEqual(last.tools[0].description, "Read a workspace file.")

    async def test_correction_during_permission_and_unconsumed_on_failure(self):
        @tool
        def write():
            raise AssertionError

        receipts = []

        async def permit(call):
            with self.assertRaises(ValueError):
                run.steer("wrong", scope="other")
            receipts.append(
                run.steer("use another file", scope="owner", kind="correct")
            )
            return True

        model = Model(Reply(tool_calls=(ToolCall("x", "write", "{}"),)), Reply("ok"))
        run = AgentRun(Agent(model, (write,)), scope="owner", permit=permit)
        self.assertEqual((await run.run()).text, "ok")
        self.assertEqual(model.requests[1].messages[-1].text, "use another file")
        self.assertEqual(await receipts[0].wait(), "processed")

        class Broken:
            async def complete(self, request):
                receipts.append(run.steer("data", kind="member"))
                raise OSError

        run = AgentRun(Agent(Broken()))
        with self.assertRaises(OSError):
            await run.run()
        self.assertEqual(await receipts[1].wait(), "unconsumed")

    async def test_stream_closes_its_only_model_request(self):
        import asyncio

        released = asyncio.Event()

        class ModelStream:
            async def complete(self, request):
                try:
                    await request.on_text("private")
                    return await asyncio.Future[Reply]()
                finally:
                    released.set()

        run = AgentRun(Agent(ModelStream()))
        async with run.stream("private") as events:
            async for event in events:
                self.assertEqual(event.run_id, run.run_id)
                if event.kind == "text":
                    self.assertEqual(event.text, "private")
                    break
        self.assertTrue(released.is_set())
        self.assertNotIn("private", repr(run.events))
        self.assertFalse(run.session.messages)

    async def test_serial_writes_split_parallel_reads_and_timeout_is_unknown(self):
        import asyncio

        log = []
        barriers = [asyncio.Event(), asyncio.Event()]

        async def read(n: int):
            if n % 2:
                barriers[n // 2].set()
            else:
                await barriers[n // 2].wait()
            log.append(n)
            return str(n)

        def save():
            log.append("write")
            if log.count("write") == 2:
                raise ConnectionResetError
            return "ok"

        calls = tuple(
            ToolCall(
                str(i),
                "save" if n is None else "read",
                "{}" if n is None else f'{{"n":{n}}}',
            )
            for i, n in enumerate([0, 1, None, 2, 3, None, 4])
        )
        observed = []
        run = AgentRun(
            Agent(
                Model(Reply(tool_calls=calls)),
                (tool(read, parallel_safe=True), tool(save, writes=True)),
                Budget(seconds=2),
            ),
            on_event=observed.append,
        )
        self.assertEqual((await run.run()).reason, "unknown")
        self.assertEqual(log, [1, 0, "write", 3, 2, "write"])
        self.assertIn("unknown", [e.status for e in observed if e.kind == "tool_done"])
        self.assertEqual(run.calls, 6)

    async def test_repeat_only_identical_failures(self):
        from yawn_agent import ToolOutput

        @tool
        def read(page: int):
            return ToolOutput("no", status="failed")

        model = Model(
            *(
                Reply(tool_calls=(ToolCall(str(i), "read", f'{{"page":{page}}}'),))
                for i, page in enumerate((1, 2, 2, 2))
            ),
            Reply("finish"),
        )
        run = AgentRun(Agent(model, (read,)))
        self.assertEqual((await run.run()).text, "finish")
        self.assertEqual(run.calls, 4)
        self.assertFalse(model.requests[-1].tools)

    async def test_partial_batch_resume_once_bound_and_no_private_continuation(self):
        from yawn_agent import Checkpoint, SessionState, Wait

        effects = []

        def write(n: int):
            effects.append(n)
            return "done"

        calls = tuple(ToolCall(str(i), "write", f'{{"n":{i}}}') for i in range(4))
        model = Model(
            Reply(tool_calls=calls, tokens=4, continuation=object()),
            Reply("done", tokens=2),
        )
        agent = Agent(
            model,
            (tool(write, writes=True, version="1"),),
            Budget(rounds=2, tokens=6, tool_calls=4),
        )
        session = SessionState()

        def review(item):
            if n := item.arguments["n"]:
                return Wait(
                    ["confirm", "ask", "external"][n - 1], "Authorize", f"file-v3-{n}"
                )

        def run():
            return AgentRun(agent, session, review=review, scope="alice")

        result = await run().run("go")
        self.assertEqual(result.reason, "waiting")
        self.assertEqual(effects, [0])
        a, b, c = result.waiting
        with self.assertRaises(ValueError):
            await AgentRun(agent, session, review=review, scope="other").resume(
                {a.id: True}
            )
        with self.assertRaises(ValueError):
            await run().resume({"other": True})
        assert session.checkpoint is not None
        with self.assertRaises(ValueError):
            session.checkpoint.dumps(lambda _: False)
        exported = session.checkpoint.dumps(lambda _: True)
        valid = {session.checkpoint.id}

        def claim(scope, key):
            if scope == "alice" and key in valid:
                valid.remove(key)
                return True
            return False

        session = SessionState(checkpoint=Checkpoint.load(exported, claim))
        with self.assertRaises(ValueError):
            Checkpoint.load(exported, claim)
        remaining = await run().resume({c.id: "received"})
        self.assertEqual(remaining.waiting, (a, b))
        self.assertEqual(effects, [0])
        result = await run().resume({a.id: True, b.id: "answer"})
        self.assertEqual(effects, [0, 1])
        self.assertEqual((result.text, result.rounds, result.tokens), ("done", 2, 6))
        self.assertEqual(model.requests[-1].remaining_tokens, 2)
        self.assertEqual(
            [m.text for m in session.messages if m.role == "tool"],
            ["done", "done", "answer", "received"],
        )
        self.assertTrue(all(m.continuation is None for m in session.messages))
        with self.assertRaises(ValueError):
            await run().resume({a.id: True})

    async def test_resource_change_invalidates_confirmation_and_clear_revokes(self):
        from yawn_agent import SessionState, Wait

        @tool
        def save():
            raise AssertionError

        call = Reply(tool_calls=(ToolCall("x", "save", "{}"),))
        agent = Agent(Model(call, call, call, Reply("refused")), (save,))
        session = SessionState()

        def run(version):
            return AgentRun(
                agent, session, review=lambda item: Wait("confirm", "Save?", version)
            )

        pending = (await run("v1").run()).waiting[0]
        self.assertEqual((await run("v2").resume({pending.id: True})).reason, "revoked")
        pending = (await run("v2").run()).waiting[0]
        session.clear()
        with self.assertRaises(ValueError):
            await run("v2").resume({pending.id: True})
        pending = (await run("v2").run()).waiting[0]
        self.assertEqual((await run("v2").resume({pending.id: False})).text, "refused")

    async def test_pause_at_dispatch_does_not_run_stale_action(self):
        from yawn_agent import SessionState

        @tool
        def save():
            raise AssertionError

        agent = Agent(
            Model(
                Reply(tool_calls=(ToolCall("x", "save", "{}"),), tokens=2),
                Reply("done", tokens=3),
            ),
            (save,),
            Budget(rounds=2, tokens=5),
        )
        session = SessionState()

        async def permit(call):
            run.steer(kind="pause")
            return True

        run = AgentRun(agent, session, permit=permit)
        self.assertEqual((await run.run("go")).reason, "paused")
        assert session.checkpoint is not None
        self.assertEqual(session.checkpoint.rounds, 1)
        self.assertEqual(
            (await AgentRun(agent, session, permit=permit).resume()).tokens, 5
        )

    async def test_child_isolation_and_aggregate_meter(self):
        import asyncio

        from yawn_agent import SharedBudget

        meter = SharedBudget(Budget(rounds=3, tokens=6, tool_calls=1))
        observed = []

        @tool
        def read():
            return "ok"

        agent = Agent(Model(), (read,))
        parent = AgentRun(agent, shared=meter, on_event=observed.append)
        parent.session.messages.append(Message("user", "private"))
        with self.assertRaises(ValueError):
            parent.child(agent, allowed_tools=frozenset({"write"}))
        reply = Reply("finished", tokens=3, input_tokens=2, output_tokens=1)
        models = [Model(reply) for _ in range(3)]
        children = [parent.child(Agent(m, (read,))) for m in models]
        results = await asyncio.gather(*(child.run("work") for child in children))
        self.assertEqual([r.reason for r in results], ["stop", "stop", "budget"])
        self.assertEqual(results[0].cost(2, 5), 9)
        self.assertEqual((meter.rounds, meter.tokens), (2, 6))
        self.assertEqual(models[0].requests[0].messages, (Message("user", "work"),))
        self.assertFalse(models[0].requests[0].tools)
        self.assertFalse(models[2].requests)
        self.assertTrue(all(e.parent_id == parent.run_id for e in observed))

    async def test_context_compaction_forgets_shortened_read_and_limits_output(self):
        from yawn_agent import ContextWindow, ReadCache, call_key

        log = []

        @tool
        def read():
            log.append(1)
            return "long result"

        model = Model(
            Reply(tool_calls=(ToolCall("a", "read", "{}"),), tokens=2),
            Reply(tool_calls=(ToolCall("b", "read", "{}"),), tokens=3),
            Reply("ok", tokens=4),
        )
        agent = Agent(
            model,
            (read,),
            budget=Budget(tokens=12),
            estimate_input=lambda request: 3,
            window=ContextWindow(chars=100, tool_chars=3),
        )
        run = AgentRun(agent, reads=ReadCache(call_key, lambda _: "duplicate"))
        self.assertEqual((await run.run("input")).text, "ok")
        self.assertEqual(log, [1, 1])
        self.assertEqual([r.input_reserve for r in model.requests], [3, 3, 3])
        self.assertEqual([r.max_output_tokens for r in model.requests], [9, 7, 4])
        self.assertEqual(len(model.requests[1].messages[-1].text), 3)
        self.assertEqual((await AgentRun(agent).run("x" * 101)).reason, "context_limit")

    async def test_final_delivery_after_repeated_failure(self):
        from yawn_agent import ToolOutput

        calls = []
        model = Model(
            *(
                Reply(tool_calls=(ToolCall(str(i), name, "{}"),))
                for i, name in enumerate(("read", "read", "read", "finish"))
            )
        )

        async def execute(item):
            calls.append(item.call.name)
            if item.call.name == "finish":
                self.assertTrue(item.step.final)
                return ToolOutput("delivered", stop=True)
            return ToolOutput("failed", status="failed")

        plan = RunPlan(
            complete=model.complete,
            preflight=lambda item: True,
            execute=execute,
            replay=lambda *_: None,
            final_tools=frozenset({"finish"}),
        )
        self.assertEqual((await AgentRun(plan).run()).reason, "stopped")
        self.assertEqual(calls, ["read", "read", "read", "finish"])

    async def test_uncertain_write_preserves_exact_remaining_batch(self):
        from yawn_agent import Checkpoint

        actions = []
        for durable in (False, True):
            saved = []
            actions.clear()

            def save():
                actions.append("save")
                raise ConnectionError

            def read():
                actions.append("read")
                return "checked"

            calls = (ToolCall("1", "save", "{}"), ToolCall("2", "read", "{}"))
            model = Model(Reply(tool_calls=calls, continuation=object()), Reply("ok"))
            agent = Agent(
                model, [tool(save, writes=True, version="1"), tool(read, version="1")]
            )
            session = agent.session(persist=saved.append if durable else None)
            result = await session.run("go")
            self.assertEqual(result.reason, "unknown")
            state = session.checkpoint
            assert state
            for record in [*saved, state]:
                loaded = Checkpoint.load(record.dumps(lambda _: True), lambda *_: True)
                self.assertEqual(loaded.operations, calls[1:])
                self.assertEqual(loaded.history[-1].call_id, "1")
                self.assertIsNone(loaded.history[-2].continuation)
            session.reconcile(result.writes[0].id, outcome="success")
            self.assertEqual((await session.resume()).text, "ok")
            self.assertEqual(actions, ["save", "read"])

    async def test_cancel_after_write_dispatch_requires_reconciliation(self):
        import asyncio

        from yawn_agent import SessionState

        entered = asyncio.Event()

        async def write():
            entered.set()
            await asyncio.Event().wait()

        model = Model(
            Reply(tool_calls=(ToolCall("op", "write", "{}"),)), Reply("verified")
        )
        agent = Agent(model, (tool(write, writes=True),))
        session = SessionState()
        task = asyncio.create_task(AgentRun(agent, session).run("write"))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        assert session.uncertain is not None
        self.assertEqual(session.uncertain.call.id, "op")
        self.assertNotEqual(session.uncertain.id, "op")
        with self.assertRaises(RuntimeError):
            session.clear()
        with self.assertRaises(RuntimeError):
            await AgentRun(agent, session).run("retry")
        with self.assertRaises(ValueError):
            session.reconcile("op", outcome="success")
        assert session.checkpoint
        session.reconcile(session.checkpoint.writes[-1].id, outcome="success")
        session.discard()
        self.assertEqual((await AgentRun(agent, session).run("check")).text, "verified")

    async def test_revoke_while_model_blocked_settles_input_receipts(self):
        import asyncio

        entered = asyncio.Event()

        class Blocked:
            async def complete(self, request):
                entered.set()
                return await asyncio.Future[Reply]()

        run = AgentRun(Agent(Blocked()))
        task = asyncio.create_task(run.run("work"))
        await entered.wait()
        note = run.steer("added")
        revoke = run.steer(kind="revoke")
        self.assertEqual((await asyncio.wait_for(task, 1)).reason, "revoked")
        self.assertEqual(await note.wait(), "unconsumed")
        self.assertEqual(await revoke.wait(), "processed")
        self.assertFalse(run.session.messages)

    async def test_pending_external_work_cannot_bypass_later_permit(self):
        from yawn_agent import Wait

        @tool
        def local():
            return "ok"

        @tool
        def remote():
            raise AssertionError

        agent = Agent(
            Model(
                Reply(
                    tool_calls=(
                        ToolCall("a", "local", "{}"),
                        ToolCall("b", "remote", "{}"),
                    )
                )
            ),
            (local, remote),
        )

        async def permit(call):
            return call.id == "a"

        def review(item):
            return Wait(
                "confirm" if item.call.id == "a" else "external", "pending", "v1"
            )

        run = AgentRun(agent, scope="account", permit=permit, review=review)
        result = await run.run()
        self.assertEqual([p.call.name for p in result.waiting], ["local"])
        second = AgentRun(
            agent, run.session, scope="account", permit=permit, review=review
        )
        self.assertEqual(
            (await second.resume({result.waiting[0].id: True})).reason, "stopped"
        )

    async def test_clear_cancels_queued_request_before_send(self):
        import asyncio

        from yawn_agent import SessionState

        queued, release = asyncio.Event(), asyncio.Event()
        sent = []

        class Queued:
            async def complete(self, request):
                queued.set()
                await release.wait()
                if await request.current():
                    sent.append(True)
                return Reply("ok")

        session = SessionState()
        run = AgentRun(Agent(Queued()), session, current=AsyncMock(return_value=True))
        task = asyncio.create_task(run.run("private"))
        await queued.wait()
        session.clear()
        release.set()
        self.assertEqual((await task).reason, "revoked")
        self.assertEqual(sent, [])

    async def test_external_work_charged_once_before_handoff(self):
        from yawn_agent import SharedBudget, Wait

        @tool
        def remote():
            raise AssertionError

        meter = SharedBudget(Budget(tool_calls=1))
        agent = Agent(
            Model(Reply(tool_calls=(ToolCall("x", "remote", "{}"),)), Reply("done")),
            (remote,),
        )

        def review(item):
            return Wait("external", "please run", "v1")

        run = AgentRun(agent, shared=meter, review=review)
        pending = (await run.run()).waiting[0]
        self.assertEqual(meter.calls, 1)
        resumed = AgentRun(agent, run.session, shared=meter, review=review)
        self.assertEqual((await resumed.resume({pending.id: "ok"})).text, "done")
        self.assertEqual(meter.calls, 1)

    async def test_review_cannot_redirect_approved_arguments(self):
        from yawn_agent import Wait

        effects = []

        def send(destinations: list[str]):
            effects.extend(destinations)

        op = ToolCall("a", "send", '{"destinations":["alice"]}')
        agent = Agent(
            Model(Reply(tool_calls=(op,)), Reply("ok")), (tool(send, writes=True),)
        )
        approval = Wait("confirm", "Send to Alice?", "alice/v1")
        run = AgentRun(agent, review=lambda _: approval)
        (request,) = (await run.run()).waiting

        def changed(item):
            item.arguments["destinations"][0] = "bob"
            return approval

        resumed = AgentRun(agent, run.session, review=changed)
        result = await resumed.resume({request.id: True})
        self.assertEqual((effects, result.reason), ([], "revoked"))

    async def test_fresh_call_id_does_not_repeat_a_settled_write_after_resume(self):
        from yawn_agent import Checkpoint, SessionState, Wait

        effects = []

        def save(n: int):
            effects.append(n)
            return "saved"

        def review(item):
            if item.arguments["n"] == 2:
                return Wait("confirm", "Save 2?", "2/v1")

        model = Model(
            Reply(
                tool_calls=(
                    ToolCall("a", "save", '{"n":1}'),
                    ToolCall("b", "save", '{"n":2}'),
                )
            ),
            Reply(tool_calls=(ToolCall("again", "save", '{ "n": 1 }'),)),
            Reply("done"),
        )
        agent = Agent(model, (tool(save, writes=True, version="1"),))
        run = AgentRun(agent, review=review)
        (request,) = (await run.run("save")).waiting
        assert run.session.checkpoint is not None
        data = run.session.checkpoint.dumps(lambda _: True)
        session = SessionState(checkpoint=Checkpoint.load(data, lambda *_: True))
        resumed = AgentRun(agent, session, review=review)
        self.assertEqual((await resumed.resume({request.id: True})).text, "done")
        self.assertEqual(effects, [1, 2])
        self.assertIn("reused", [e.kind for e in resumed.events])

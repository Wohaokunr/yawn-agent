"""Exercise public Route bindings with the real pool, Endpoint and stream readers."""

import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, patch

from yawn_inference import InferenceError, Route

from yawn_agent import (
    Agent,
    Budget,
    ModelError,
    SessionGroup,
    SharedBudget,
    Simulation,
    Team,
    Wait,
    tool,
)

ROUTE = Route("m", "https://test.invalid/v1", "first-test-credential")


def response(text="done", *, call=None, arguments="{}"):
    calls = (
        [Row(id="c", type="function", function=Row(name=call, arguments=arguments))]
        if call
        else []
    )
    message = Row(content=None if call else text, tool_calls=calls)
    return Row(
        choices=[Row(message=message, finish_reason="tool_calls" if call else "stop")],
        usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    )


class Stream:
    def __init__(self, *chunks):
        self.chunks = iter(chunks)
        self.close = AsyncMock()

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = next(self.chunks, None)
        if item is None:
            raise StopAsyncIteration
        return Row(
            choices=[
                Row(delta=Row(content=item), finish_reason="stop" if not item else None)
            ]
        )


def sdk(create):
    return Row(chat=Row(completions=Row(create=create)), close=AsyncMock())


class Routes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.create = AsyncMock(return_value=response())
        self.clients = []

        def connect(*args, **kwargs):
            client = sdk(self.create)
            self.clients.append(client)
            return client

        factory = patch("yawn_inference.clients.new_client", side_effect=connect)
        self.connect = factory.start()
        self.addCleanup(factory.stop)

    async def asyncTearDown(self):
        for client in self.clients:
            client.close.assert_awaited_once()
        self.assertFalse(asyncio.all_tasks() - {asyncio.current_task()})

    async def test_lazy_binding_and_approval_resume(self):
        writes = []

        @tool(writes=True, version="1")
        def save():
            writes.append(True)
            return "saved"

        self.create.side_effect = [response(call="save"), response()]
        agent = Agent(ROUTE, tools=[save])
        chat = agent.session(scope="a", review=lambda _: Wait("confirm", "save?", "1"))
        self.connect.assert_not_called()
        (approval,) = (await chat.run("save")).waiting
        self.clients[0].close.assert_awaited_once()
        self.assertEqual(writes, [])
        self.assertNotIn(ROUTE.key, repr((agent, chat.snapshot(), chat.checkpoint)))
        result = await chat.turn().resume({approval.id: True})
        self.assertEqual((result.text, result.attempts, result.tokens), ("done", 2, 10))
        self.assertEqual(writes, [True])
        self.assertEqual(len(self.clients), 2)

    async def test_child_shares_the_running_parent_pool(self):
        @tool
        async def delegate():
            return (await parent.child(Agent()).run("subtask")).text

        self.create.side_effect = [
            response(call="delegate"),
            response("child"),
            response(),
        ]
        parent = (
            Agent(ROUTE, tools=[delegate]).session(shared=SharedBudget(Budget())).turn()
        )
        result = await parent.run("parent")
        self.assertEqual((result.text, result.attempts), ("done", 2))
        self.assertEqual(self.create.await_count, 3)
        self.assertEqual(
            self.create.await_args.kwargs["messages"][-1]["content"], "child"
        )
        self.connect.assert_called_once()

    async def test_join_background_child_before_closing_connection(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        children = []

        async def request(**params):
            last = params["messages"][-1]
            if last["content"] == "child":
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    stopped.set()
            return response(call="delegate") if last["role"] == "user" else response()

        @tool
        async def delegate():
            children.append(asyncio.create_task(parent.child(Agent()).run("child")))
            await started.wait()
            return "sent"

        self.create.side_effect = request
        parent = (
            Agent(ROUTE, tools=[delegate]).session(shared=SharedBudget(Budget())).turn()
        )
        try:
            await asyncio.wait_for(parent.run("parent"), 2)
            self.assertTrue(stopped.is_set())
            self.assertTrue(children[0].done())
            self.connect.assert_called_once()
        finally:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)

    async def test_group_parallelism_and_route_identity(self):
        prompts = {i: str(i) for i in range(6)}
        arrived = asyncio.Event()
        waiting = set()

        async def request(**params):
            prompt = params["messages"][-1]["content"]
            waiting.add(prompt)
            if len(waiting) == len(prompts):
                arrived.set()
            await arrived.wait()
            return response(prompt)

        self.create.side_effect = request
        other = replace(ROUTE, key="second-test-credential")
        group = SessionGroup(
            {i: Agent(other if i == 0 else replace(ROUTE)).session() for i in prompts}
        )
        results = await asyncio.wait_for(group.collect(prompts), 2)
        self.assertEqual({i: r.text for i, r in results.items()}, prompts)
        self.assertEqual(
            {c.args[1] for c in self.connect.call_args_list}, {ROUTE.key, other.key}
        )
        self.assertEqual(len(self.clients), 2)

    async def test_team_override_and_cleanup(self):
        lead = Agent(name="editor")
        member = Agent(replace(ROUTE, model="review"), name="reader")
        self.create.side_effect = [
            response(
                call="ask_team", arguments='{"tasks":[{"to":"reader","task":"read"}]}'
            ),
            response("checked"),
            response(),
        ]
        team = Team(members=[lead, member], model=ROUTE, leader=lead)
        self.assertTrue((await team.run("write")).completed)
        self.assertEqual(
            [c.kwargs["model"] for c in self.create.await_args_list],
            ["m", "review", "m"],
        )
        self.assertEqual(len(self.clients), 2)

    async def test_simulation_shares_one_client_across_steps(self):
        class World:
            def initial(self, names):
                return {}

            def observe(self, state, name):
                return {"actions": {}}

            def advance(self, state, step, actions):
                return {n: {"ok": True} for n in actions}

        self.create.return_value = response('{"action":"wait"}')
        sim = Simulation(
            model=ROUTE,
            agents=[Agent(name=n) for n in "abc"],
            world=World(),
            concurrency=3,
        )
        await sim.run(3)
        self.assertEqual((sim.step, self.create.await_count), (3, 9))
        self.connect.assert_called_once()

    async def test_failed_initialization_leaves_pool_available_for_other_members(self):
        healthy = sdk(self.create)
        self.connect.side_effect = [ValueError("initialization"), healthy]
        group = SessionGroup({name: Agent(ROUTE).session() for name in "abc"})
        results = await group.collect({name: name for name in group})
        self.assertEqual(
            [r.reason for r in results.values()], ["unavailable", "stop", "stop"]
        )
        self.assertEqual(self.connect.call_count, 2)
        healthy.close.assert_awaited_once()

    async def test_failure_and_timeout(self):
        for reason in ("server", "timeout"):
            self.create.side_effect = InferenceError(reason)
            chat = Agent(ROUTE).session()
            with self.assertRaisesRegex(ModelError, reason):
                await chat.run("hello")
            self.assertFalse(chat.messages)
            self.clients[-1].close.assert_awaited_once()

    async def test_high_level_stream_and_backpressure(self):
        async def show(text):
            await asyncio.sleep(0)
            seen.append(text)

        agent = Agent(ROUTE)
        for run in (agent.run, agent.session().run):
            seen = []
            reader = Stream("a", "b", "")
            self.create.return_value = reader
            result = await run("hello", on_text=show)
            self.assertEqual(
                (seen, result.text, result.attempts), (["a", "b"], "ab", 1)
            )
            self.assertTrue(result.committed)
            reader.close.assert_awaited_once()
            self.assertTrue(self.create.await_args.kwargs["stream"])

    async def test_callback_failure_and_cancellation_close_stream(self):
        for error in (
            RuntimeError("display"),
            InferenceError("budget"),
            ModelError("revoked"),
            asyncio.CancelledError(),
        ):
            reader = Stream("one", "two", "")
            self.create.return_value = reader
            chat = Agent(ROUTE).session()
            callback = AsyncMock(side_effect=error)
            turn = chat.turn(on_text=callback)
            with self.assertRaises(type(error)) as caught:
                await turn.run("hello")
            if not isinstance(error, asyncio.CancelledError):
                self.assertEqual(turn.result.attempts, 1)
            self.assertIs(caught.exception, error)
            callback.assert_awaited_once_with("one")
            self.assertFalse(chat.messages)
            reader.close.assert_awaited_once()
            self.clients[-1].close.assert_awaited_once()

    async def test_external_cancel_during_preview(self):
        reader = Stream("a", "b", "")
        self.create.return_value = reader
        entered = asyncio.Event()

        async def display(text):
            entered.set()
            await asyncio.Event().wait()

        chat = Agent(ROUTE).session()
        task = asyncio.create_task(chat.run("go", on_text=display))
        await entered.wait()
        self.assertEqual(next(reader.chunks), "b")  # no read-ahead while blocked
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        reader.close.assert_awaited_once()
        self.assertFalse(chat.busy)
        self.assertFalse(chat.messages)

    async def test_revocation_stops_publishing(self):
        reader = Stream("a", "b", "")
        self.create.return_value = reader
        display = AsyncMock()

        async def current():
            return not display.await_count

        chat = Agent(ROUTE).session(current=current)
        result = await chat.run("go", on_text=display)
        self.assertEqual(result.reason, "revoked")
        display.assert_awaited_once_with("a")
        self.assertFalse(chat.messages)
        reader.close.assert_awaited_once()

    async def test_abandoned_event_stream_cancels_provider(self):
        started = asyncio.Event()

        async def request(**params):
            started.set()
            await asyncio.Event().wait()

        self.create.side_effect = request
        run = Agent(ROUTE).session().turn()
        async with run.stream("go") as events:
            await anext(events)
            await started.wait()
        self.assertEqual(run.result.reason, "cancelled")
        self.clients[0].close.assert_awaited_once()

    async def test_incomplete_stream_never_commits_or_restarts(self):
        chat = Agent(ROUTE).session()
        reader = Stream("one")
        self.create.return_value = reader
        show = AsyncMock()
        with self.assertRaisesRegex(ModelError, "stream_interrupted"):
            await chat.run("hello", on_text=show)
        show.assert_awaited_once_with("one")
        reader.close.assert_awaited_once()
        self.create.assert_awaited_once()
        self.assertFalse(chat.messages)


class IndependentLoops(unittest.TestCase):
    def test_same_definition_can_run_on_new_loops(self):
        clients = [sdk(AsyncMock(return_value=response())) for _ in range(2)]
        with patch("yawn_inference.clients.new_client", side_effect=clients):
            agent = Agent(ROUTE)
            for client in clients:
                self.assertTrue(asyncio.run(agent.run("work")).completed)
                client.close.assert_awaited_once()

    def test_contended_budget_preserves_charges_across_independent_loops(self):
        account = SharedBudget(Budget(rounds=6, tokens=20))
        group = SessionGroup({n: Agent(ROUTE).session(shared=account) for n in "ab"})
        with patch(
            "yawn_inference.clients.new_client",
            side_effect=lambda *a, **k: sdk(AsyncMock(return_value=response())),
        ) as connect:
            for rounds in (2, 4):
                results = asyncio.run(group.collect({"a": "a", "b": "b"}))
                self.assertTrue(all(r.completed for r in results.values()))
                self.assertEqual(account.tokens, rounds * 5)
            results = asyncio.run(group.collect({"a": "a", "b": "b"}))
            self.assertTrue(all(r.reason == "budget" for r in results.values()))
            self.assertEqual(connect.call_count, 2)

    def test_bad_source_rejected_before_run(self):
        for invalid in (
            "model",
            object(),
            Route,
            Row(complete=1),
            Row(complete=lambda _: 1),
        ):
            with self.assertRaisesRegex(TypeError, "model"):
                Agent(invalid)

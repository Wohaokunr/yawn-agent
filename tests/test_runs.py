import asyncio
import gc
import sys
import unittest
import weakref

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Message,
    ModelRequest,
    Reply,
    SessionState,
    Team,
    Tool,
    ToolCall,
    ToolSpec,
)

PROMPT = Message("user", "test")
CALL = ToolCall("call_1", "test", "{}")


class Tests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(sys.implementation.name == "cpython", "reference counting")
    async def test_completed_chat_releases_model_without_cyclic_collection(self):
        class Offline:
            async def complete(self, request):
                return Reply("done")

        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        model = Offline()
        ref = weakref.ref(model)
        self.assertEqual((await Agent(model).session().run("hello")).text, "done")
        del model
        self.assertIsNone(ref())

        model = Offline()
        ref = weakref.ref(model)
        lead, peer = Agent(name="A"), Agent(name="B")
        team = Team(model=model, members=[lead, peer], leader=lead)
        self.assertEqual((await team.run("hello")).text, "done")
        del team, model
        await asyncio.sleep(0)
        self.assertIsNone(ref())

    async def test_sessions_and_reuse(self):
        class Echo:
            async def complete(self, request: ModelRequest) -> Reply:
                await asyncio.sleep(0)
                return Reply(request.messages[-1].text)

        agent = Agent(Echo())
        runs = [AgentRun(agent, SessionState()) for _ in range(5)]
        answers = await asyncio.gather(
            *(run.run(Message("user", str(i))) for i, run in enumerate(runs))
        )
        self.assertEqual([a.text for a in answers], list("01234"))
        with self.assertRaises(RuntimeError):
            await runs[0].run(PROMPT)

    async def test_cancel_failure_and_recovery(self):
        event = asyncio.Event()

        class Model:
            async def complete(self, request):
                event.set()
                return await asyncio.Future[Reply]()

        session = SessionState()
        task = asyncio.create_task(AgentRun(Agent(Model()), session).run(PROMPT))
        await event.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        class Fails:
            async def complete(self, request):
                raise ValueError

        with self.assertRaises(ValueError):
            await AgentRun(Agent(Fails()), session).run(PROMPT)
        self.assertEqual(session.messages, [])

        class Good:
            async def complete(self, request):
                return Reply("done")

        self.assertEqual(
            (await AgentRun(Agent(Good()), session).run(PROMPT)).text, "done"
        )

    async def test_denied_duplicate_and_budget(self):
        calls = []

        async def execute(args):
            calls.append(args)
            return "done"

        class Model:
            async def complete(self, request):
                return reply

        async def deny(call):
            return False

        tool = Tool(ToolSpec("test", "test", {}), execute)
        agent = Agent(Model(), (tool,))
        reply = Reply(tool_calls=(CALL, CALL))
        outcome = await AgentRun(agent, SessionState()).run(PROMPT)
        self.assertEqual(outcome.reason, "invalid_calls")
        reply = Reply(tool_calls=(CALL,))
        self.assertEqual(
            (await AgentRun(agent, SessionState(), deny).run(PROMPT)).reason, "stopped"
        )
        low = Agent(Model(), (tool,), Budget(tokens=2))
        self.assertEqual(
            (await AgentRun(low, SessionState()).run(PROMPT)).reason, "usage_missing"
        )
        reply = Reply(tool_calls=(CALL,), tokens=3)
        self.assertEqual(
            (await AgentRun(low, SessionState()).run(PROMPT)).reason, "budget"
        )
        self.assertFalse(calls)

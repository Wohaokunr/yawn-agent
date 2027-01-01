"""The actual OpenAI SDK encodes these requests. Only the HTTP transport is local."""

import json
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx2
from openai import AsyncOpenAI
from yawn_inference import Route

from examples.fruit import TREES, eat, forage
from examples.orchard import Orchard
from yawn_agent import Agent, Budget, Simulation, Team, tool

ROUTE = Route("gpt-6-luna", "https://api.openai.com/v1", "test-only", api="responses")


def call(name, **arguments):
    return {
        "type": "function_call",
        "name": name,
        "arguments": json.dumps(arguments),
        "status": "completed",
    }


@contextmanager
def responses(*answers):
    """Serve a fixed transcript, rejecting additional requests or unclosed clients."""
    requests, clients = [], []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        n = len(requests)
        assert request.url.path == "/v1/responses"
        assert body["model"] == ROUTE.model and body["store"] is False
        answer = answers[n - 1]
        if isinstance(answer, str):
            output = [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "id": f"msg_{n}",
                    "content": [
                        {"type": "output_text", "text": answer, "annotations": []}
                    ],
                }
            ]
        else:
            output = [
                {**item, "id": f"fc_{n}_{i}", "call_id": f"call_{n}_{i}"}
                for i, item in enumerate(answer)
            ]
        data = {
            "id": f"resp_{n}",
            "object": "response",
            "model": ROUTE.model,
            "created_at": n,
            "status": "completed",
            "output": output,
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        }
        if not body["stream"]:
            return httpx2.Response(200, json=data)
        events = []
        if isinstance(answer, str):
            events.extend(
                {"type": "response.output_text.delta", "delta": part}
                for part in (answer[:1], answer[1:])
                if part
            )
        else:
            events.append(
                {"type": "response.function_call_arguments.delta", "delta": '{"a":'}
            )
        events.append({"type": "response.completed", "response": data})
        sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx2.Response(
            200, text=sse, headers={"content-type": "text/event-stream"}
        )

    def make(url, key, *, proxy, retry):
        assert not retry
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
        clients.append(http)
        return AsyncOpenAI(
            api_key="test-only", base_url=url, http_client=http, max_retries=0
        )

    with patch("yawn_inference.clients.new_client", make):
        yield requests
    assert len(requests) == len(answers)
    assert all(client.is_closed for client in clients)


class OnlineAPI(unittest.IsolatedAsyncioTestCase):
    async def test_forage_verifies_physical_effect_even_on_duplicate_proposal(self):
        count = [call("count_fruit", tree_id=n) for n in (1, 2)]
        pick = call("pick_fruit", tree_id=2, amount=4)
        with responses(count, [pick, pick], "吃饱了") as requests:
            result, trees, person = await forage(ROUTE)
        self.assertEqual((trees, person), ({1: 3, 2: 3}, {"hunger": 0}))
        self.assertEqual((result.rounds, result.attempts, result.tokens), (3, 3, 15))
        self.assertEqual([w.status for w in result.writes], ["success", "not_executed"])
        self.assertEqual([r["output"] for r in requests[1]["input"][-2:]], ["3", "7"])
        self.assertEqual(
            [r["call_id"] for r in requests[1]["input"][-2:]], ["call_1_0", "call_1_1"]
        )
        with responses("吃饱了"):
            claim, untouched, hungry = await forage(ROUTE)
        self.assertTrue(claim.completed)
        self.assertFalse(claim.writes)
        self.assertEqual((untouched, hungry), (TREES, {"hunger": 80}))

    async def test_invalid_and_contested_actions(self):
        trees, person = TREES.copy(), {"hunger": 80}
        for tree, amount in [(3, 1), (1, 4), (2, 0), (2, -1), (2, 5), (2, 8)]:
            self.assertFalse(eat(trees, person, tree, amount))
        self.assertEqual((trees, person), (TREES, {"hunger": 80}))
        action = '{"action":"pick","target":"2/4"}'
        agents = [Agent(name=n) for n in "ab"]
        sim = Simulation(world=Orchard(), agents=agents, model=ROUTE, talk=False)
        with responses(action, action):
            await sim.run(1)
        self.assertEqual(sim.state["trees"], {"1": 3, "2": 3})
        self.assertEqual(
            sorted(p["hunger"] for p in sim.state["people"].values()), [0, 80]
        )
        record = sim.snapshot()
        self.assertEqual(record["budget"]["rounds"], 2)
        outcomes = record["frames"][0]["outcomes"]
        self.assertCountEqual(
            [o["reason"] for o in outcomes.values()], ["picked", "unavailable"]
        )
        replay = Simulation(world=Orchard(), agents=agents, talk=False)
        replay.replay(json.loads(json.dumps(record)))
        self.assertEqual(replay.state, sim.state)

    async def test_single_decision_and_illegal_intent(self):
        for target, expected in (("2/4", 0), ("3/1", 80), ("1/4", 80)):
            sim = Simulation(
                world=Orchard(), agents=[Agent(name="a")], model=ROUTE, talk=False
            )
            with responses(
                json.dumps({"action": "pick", "target": target})
            ) as requests:
                await sim.run(1)
            self.assertNotIn("tools", requests[0])
            self.assertEqual(sim.state["people"]["a"]["hunger"], expected)
            self.assertEqual(sim.state["trees"]["2"], 3 if expected == 0 else 7)

    async def test_streaming_tool_and_budget(self):
        calls = []

        @tool
        def add(a: int, b: int) -> int:
            calls.append((a, b))
            return a + b

        agent = Agent(
            ROUTE,
            tools=[add],
            budget=Budget(tokens=100, max_output_tokens=80),
            estimate_input=lambda _: 30,
        )
        display = AsyncMock()
        with responses([call("add", a=14, b=28)], "42") as sent:
            answer = await agent.session().run("14 + 28", on_text=display)
        self.assertEqual([item["max_output_tokens"] for item in sent], [70, 65])
        self.assertTrue(all(item["stream"] for item in sent))
        self.assertEqual(calls, [(14, 28)])
        self.assertEqual([c.args[0] for c in display.await_args_list], ["4", "2"])
        self.assertEqual(
            (answer.text, answer.attempts, answer.input_tokens, answer.output_tokens),
            ("42", 2, 6, 4),
        )

    async def test_team_roundtrip(self):
        writer, reader = Agent(name="writer"), Agent(name="reader")
        team = Team(model=ROUTE, members=[writer, reader], leader=writer)
        with responses(
            [call("ask_team", tasks=[{"to": "reader", "task": "review"}])],
            "checked",
            "ready",
        ) as sent:
            result = await team.run("draft")
        self.assertTrue(result.completed)
        self.assertEqual(result.text, "ready")
        self.assertIn("checked", sent[-1]["input"][-1]["output"])

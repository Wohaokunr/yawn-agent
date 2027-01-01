"""Use the actual Client and adapter with an offline transport."""

import json
import unittest
from unittest.mock import patch

from yawn_inference import Client, Completion, Invocation, Route

from yawn_agent import Agent, ModelError, ModelRequest, Team
from yawn_agent.integrations.inference import InferenceModel


class Offline:
    async def complete(self, route, request, timeout):
        if request.messages[-1]["role"] == "tool":
            return Completion(json.loads(request.messages[-1]["content"])["Reviewer"])
        if request.tools:
            call = Invocation(
                "id", "ask_team", '{"tasks":[{"to":"Reviewer","task":"review"}]}'
            )
            return Completion(calls=(call,), finish="tool_calls")
        return Completion("reviewed")


class Ownership(unittest.IsolatedAsyncioTestCase):
    async def test_owned_model_closes_on_error_after_real_team_calls(self):
        clients = []

        def create(routes):
            self.assertEqual(routes["default"].api, "responses")
            client = Client(routes, transport=Offline())
            clients.append(client)
            return client

        route = Route("local", "https://example.invalid", "offline", api="responses")
        lead, reviewer = Agent(name="Lead"), Agent(name="Reviewer")
        team = Team(
            model=route,
            members=[lead, reviewer],
            leader=lead,
            peers={"Lead": ["Reviewer"]},
        )
        with patch("yawn_inference.Client", side_effect=create):

            def fail(result):
                self.assertEqual(result.text, "reviewed")
                raise RuntimeError("host")

            with self.assertRaisesRegex(RuntimeError, "host"):
                await team.run("draft", check=fail)
        self.assertEqual(len(clients), 1)
        with self.assertRaisesRegex(ModelError, "closed"):
            await InferenceModel(clients[0]).complete(ModelRequest(()))

    async def test_borrowed_client_remains_usable(self):
        route = Route("local", "https://example.invalid", "offline")
        async with Client({"default": route}, transport=Offline()) as client:
            model = InferenceModel(client)
            lead = Agent(model, name="Lead")
            self.assertTrue(
                (await Team(members=[lead], leader=lead).run("one")).completed
            )
            self.assertEqual((await Agent(model).run("two")).text, "reviewed")

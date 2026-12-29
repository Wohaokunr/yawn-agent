"""Exercise the entire adapter loop using an offline transport."""

import asyncio

from yawn_agent import Agent, AgentRun, AgentSession, Message, Tool, ToolSpec
from yawn_agent_inference import InferenceModel
from yawn_inference import Client, Completion, Invocation, Request, Route


class Offline:
    async def complete(
        self, route: Route, request: Request, timeout: float
    ) -> Completion:
        last = request.messages[-1]
        if last["role"] == "user":
            assert request.tools[0]["function"]["name"] == "add"
            return Completion(
                calls=(Invocation("x", "add", '{"a":3,"b":8}'),), finish="tool_calls"
            )
        assert last["tool_call_id"] == "x"
        return Completion(last["content"])


async def add(values):
    return str(values["a"] + values["b"])


async def main():
    route = Route("example", "https://example.invalid", "offline")
    async with Client({"default": route}, transport=Offline()) as client:
        spec = ToolSpec(
            "add",
            "add two integers",
            {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "required": ["a", "b"],
            },
        )
        definition = Agent(InferenceModel(client), (Tool(spec, add),))
        session = AgentSession()
        answer = await AgentRun(definition, session).run(Message("user", "3+8"))
        assert answer.text == "11"
        print(answer.text)


if __name__ == "__main__":
    asyncio.run(main())

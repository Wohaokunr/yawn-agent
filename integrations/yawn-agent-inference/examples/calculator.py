"""Exercise the entire adapter loop using an offline transport."""

import asyncio

from yawn_agent import Agent, tool
from yawn_inference import Client, Completion, Invocation, Request, Route

from yawn_agent_inference import InferenceModel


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


@tool
def add(a: int, b: int) -> str:
    """Add two integers."""
    return str(a + b)


async def main():
    route = Route("example", "https://example.invalid", "offline")
    async with Client({"default": route}, transport=Offline()) as client:
        session = Agent(InferenceModel(client), tools=[add]).session()
        answer = await session.run("3+8")
        assert answer.text == "11"
        print(answer.text)


if __name__ == "__main__":
    asyncio.run(main())

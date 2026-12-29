"""No credentials or network required."""

import asyncio

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Message,
    ModelRequest,
    Reply,
    Tool,
    ToolCall,
    ToolSpec,
)


class CalculatorModel:
    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if last.role == "user":
            assert request.tools[0].name == "add"
            return Reply(
                tool_calls=(ToolCall("calc_A", "add", '{"a":14,"b":28}'),),
                finish="tool_calls",
            )
        assert last.role == "tool" and last.call_id == "calc_A"
        return Reply(last.text)


async def add(args: dict[str, object]) -> str:
    a, b = args["a"], args["b"]
    if not isinstance(a, int) or not isinstance(b, int):
        raise ValueError("Expected two integers")
    return str(a + b)


async def main() -> None:
    spec = ToolSpec(
        "add",
        "Add integers",
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    )
    definition = Agent(CalculatorModel(), (Tool(spec, add),))
    session = AgentSession()
    run = AgentRun(definition, session)
    result = await run.run(Message("user", "14 + 28"))
    assert result.text == "42"
    assert [e.kind for e in run.events] == ["model", "tool", "model"]
    print(result.text)


if __name__ == "__main__":
    asyncio.run(main())

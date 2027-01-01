"""Offline replay of an audited synthetic proposal. No host or production trace input."""

from __future__ import annotations

import asyncio
import json
from typing import Literal

from yawn_agent import Agent, AgentRun, ModelRequest, Reply, ToolCall, Wait, tool


async def replay(policy: Literal["allow", "deny", "hidden"]) -> dict:
    class Fixture:
        async def complete(self, request: ModelRequest) -> Reply:
            if request.messages[-1].role == "tool":
                return Reply("Acknowledged synthetic result.", attempts=0)
            return Reply(
                tool_calls=(ToolCall("1", "archive", '{"name":"notes.txt"}'),),
                attempts=0,
            )

    def archive(name: Literal["notes.txt"]):
        raise AssertionError("No real implementation is bound in replay")

    agent = Agent(Fixture(), [tool(archive, writes=True)])
    visible = frozenset() if policy == "hidden" else frozenset({"archive"})
    check = await AgentRun(agent, allowed_tools=visible, dry_run=True).run("fixture")
    decision = check.checks[0]
    outcome = {
        "preflight": decision.reason,
        "proposal": decision.call.name,
        "policy": policy,
    }
    if not decision.ready:
        return outcome
    # An external answer is synthetic and comes only from this fixture.
    session = agent.session(
        scope="fixture",
        allowed_tools=visible,
        review=lambda _: Wait("external", "Synthetic archive result", "test-only"),
    )
    run = await session.run("fixture")
    answer = await session.resume(
        {run.waiting[0].id: "simulated" if policy == "allow" else False}
    )
    result = next(m.text for m in session.messages if m.role == "tool")
    assert answer.dispatched == 0 and answer.attempts == 0
    return {**outcome, "output": result, "dispatched": answer.dispatched}


async def main() -> None:
    permitted, denied, hidden = [await replay(p) for p in ("allow", "deny", "hidden")]
    assert (
        permitted["output"] == "simulated" and denied["output"] == "Request declined."
    )
    assert hidden["preflight"] == "unavailable" and "output" not in hidden
    print(json.dumps([permitted, denied, hidden]))


if __name__ == "__main__":
    asyncio.run(main())

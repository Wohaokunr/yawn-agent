"""Pyright checks. No runtime or development dependencies on typing extensions."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from yawn_agent import Agent, AgentRun, Model, Structured


@dataclass
class Answer:
    answer: int


if TYPE_CHECKING:

    async def check(model: Model) -> None:
        from typing_extensions import assert_type

        output = Structured(Answer)
        agent = Agent(model, output=output)
        session = agent.session()
        assert_type((await session.run("test")).value, Answer | None)
        assert_type((await AgentRun(agent).run("test")).require(), Answer)
        chat = Agent(model).session()
        assert_type((await chat.run("test", output=output)).require(), Answer)
        assert_type((await chat.turn(output=output).run("test")).value, Answer | None)

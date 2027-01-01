# pyright: reportUnnecessaryTypeIgnoreComment=error
"""Pyright checks. The assert_type import is for static checking only."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from yawn_agent import (
    Agent,
    AgentRun,
    Model,
    SessionGroup,
    SessionState,
    Structured,
    Team,
    Tool,
    WorkerPool,
    WriteReceipt,
    tool,
)


@dataclass
class Answer:
    answer: int


if TYPE_CHECKING:

    async def check(model: Model) -> None:
        from typing_extensions import assert_type
        from yawn_inference import Route

        async def display(text: str) -> None:
            pass

        route = Route("m", "https://test.invalid", "test")
        official = Agent(model=route, output=Answer)
        assert_type((await official.run("one", on_text=display)).require(), Answer)
        chat_run = official.session().turn(on_text=display)
        assert_type(chat_run, AgentRun[Answer])
        assert_type(
            (await official.session().run("two", on_text=display)).require(), Answer
        )
        Agent(model=1)  # pyright: ignore[reportArgumentType]
        await official.run("bad", on_text=str)  # pyright: ignore[reportArgumentType]

        @dataclass
        class Note:
            text: str

        def total(values: list[int]) -> int:
            return sum(values)

        @tool(writes=True, version="v1")
        def archive(key: str) -> str:
            return key

        assert_type(archive, Tool)
        assert_type(tool(total), Tool)
        direct = Agent(model, output=Answer).session()
        other = Agent(model, output=Note).session()
        assert_type((await direct.run("test")).require(), Answer)
        assert_type((await direct.resume()).value, Answer | None)
        assert_type((await direct.turn(output=Note).resume()).require(), Note)
        assert_type((await direct.run()).issue, tuple[str, str] | None)
        tool(thread_limit="two")  # pyright: ignore[reportArgumentType]
        Structured(Answer, validate=lambda _: 1)  # pyright: ignore[reportArgumentType]
        assert_type((await direct.run("test", output=Note)).require(), Note)
        group = SessionGroup({"a": direct, "b": other})
        votes = await group.collect({"a": "one", "b": "two"}, output=Answer)
        assert_type(votes["b"].require(), Answer)
        output = Structured(Answer)
        agent = Agent(model, output=output)
        session = agent.session()
        assert_type((await session.run("test")).value, Answer | None)
        assert_type((await AgentRun(agent).run("test")).require(), Answer)
        chat = Agent(model).session()
        assert_type((await chat.run("test", output=output)).require(), Answer)
        assert_type((await chat.turn(output=output).run("test")).value, Answer | None)
        decisions = await SessionGroup({"a": chat}).collect(
            {"a": "vote"}, output=output
        )
        assert_type(decisions["a"].require(), Answer)

        leader = Agent(model, output=Answer, name="editor")
        team = Team([leader, Agent(model, output=Note, name="reviewer")], leader=leader)
        assert_type((await team.run("check")).require(), Answer)
        assert_type((await team.session().run("check")).require(), Answer)
        assert_type(AgentRun(agent, SessionState()).session, SessionState)

        async def lookup(text: str) -> int:
            return len(text)

        pool = WorkerPool(lambda: (1, 1))
        assert_type(await pool.map(lookup, {"one": "test"}), dict[str, int])

        assert_type(session.uncertain, WriteReceipt | None)
        if receipt := session.uncertain:
            session.reconcile(receipt.id, outcome="success")
            session.reconcile(receipt.id, outcome="ok")  # pyright: ignore[reportArgumentType]
        await session.run("test", output=42)  # pyright: ignore[reportCallIssue,reportArgumentType]
        await group.collect({1: "wrong key"})  # pyright: ignore[reportArgumentType]
        await session.run("test", allowed_tools="private")  # pyright: ignore[reportArgumentType]
        tool(42)  # pyright: ignore[reportCallIssue,reportArgumentType]

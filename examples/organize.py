"""Organize a single fixture in a temporary workspace. No network or account."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Budget,
    Checkpoint,
    Event,
    Invocation,
    ModelRequest,
    Reply,
    SharedBudget,
    ToolCall,
    Wait,
    tool,
)


class Offline:
    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if last.role == "tool":
            return Reply(last.text, tokens=3)
        if last.text == "List files":
            return Reply(tool_calls=(ToolCall("scan", "inventory", "{}"),), tokens=2)
        if last.text == "What changed?":
            return Reply(request.messages[-2].text, tokens=2)
        call = ToolCall("move", "archive", '{"name":"notes.txt"}')
        return Reply(tool_calls=(call,), tokens=4)


async def organize(folder: Path) -> None:
    source = folder / "notes.txt"
    source.write_text("offline example", encoding="utf-8")
    target = folder / "archive" / source.name
    target.parent.mkdir()

    @tool
    def inventory() -> str:
        """List plain files directly in this workspace."""
        return ", ".join(p.name for p in folder.iterdir() if p.is_file())

    def archive(name: Literal["notes.txt"]) -> str:
        """Move the approved note into the archive."""
        (folder / name).rename(target)
        return f"Archived {name}"

    async def permit(call: ToolCall) -> bool:
        return call.name == "inventory" or (source.is_file() and not target.exists())

    def review(item: Invocation) -> Wait | None:
        if item.call.name == "archive":
            return Wait(
                "confirm",
                "Archive notes.txt?",
                f"archive/notes.txt@{source.stat().st_mtime_ns}",
            )
        return None

    def observe(event: Event) -> None:
        if event.kind in {"waiting", "tool_done", "end"}:
            print(event.run_id[:6], event.kind, event.tool, event.status)

    model = Offline()
    account = SharedBudget(Budget(rounds=6, tokens=30, tool_calls=2))
    assistant = Agent(
        model,
        (inventory, tool(archive, writes=True)),
        instructions="Organize only listed files.",
    )
    session = AgentSession()

    def turn() -> AgentRun:
        return AgentRun(
            assistant,
            session,
            scope="demo",
            permit=permit,
            shared=account,
            review=review,
            on_event=observe,
        )

    run = turn()
    scout = run.child(
        Agent(model, (inventory,)), allowed_tools=frozenset({"inventory"})
    )
    files = await scout.run("List files")
    result = await run.run(f"Archive {files.text}")
    (confirmation,) = result.waiting
    assert source.exists() and not target.exists()
    print(confirmation.wait.prompt)

    # This isolated fixture contains public data only. Real hosts authenticate
    # the reply and atomically claim the stored checkpoint in their own store.
    snapshot = session.checkpoint
    assert snapshot
    stored = snapshot.dumps(
        lambda c: c.scope == "demo" and not any(m.media for m in c.history)
    )
    claims = {snapshot.id: "demo"}
    session = AgentSession(
        checkpoint=Checkpoint.load(
            stored, lambda owner, key: claims.pop(key, None) == owner
        )
    )
    result = await turn().resume({confirmation.id: True})  # Simulated owner reply
    assert result.tokens == 7 and target.is_file() and not source.exists()
    answer = await turn().run("What changed?")
    assert answer.text == "Archived notes.txt" and account.calls == 2
    print(answer.text)


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        asyncio.run(organize(Path(root)))

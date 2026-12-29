"""Organize a single fixture in a temporary workspace. No network or account."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from yawn_agent import (
    Agent,
    AgentSession,
    Budget,
    Checkpoint,
    Event,
    Invocation,
    ModelError,
    ModelRequest,
    Reply,
    SharedBudget,
    ToolCall,
    ToolContext,
    Wait,
    tool,
)


class Offline:
    disconnected = False

    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if last.role == "tool":
            if last.call_id == "move" and not self.disconnected:
                self.disconnected = True
                raise ModelError("offline", tokens=1)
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

    receipts: list[str] = []

    def archive(name: Literal["notes.txt"], ctx: ToolContext) -> str:
        """Move the approved note into the archive."""
        if target.exists():
            raise FileExistsError
        (folder / name).rename(target)
        receipts.append(ctx.operation_id)
        return f"Archived {name}"

    async def permit(call: ToolCall) -> bool:
        # The host authorizes reading the receipt after the same file moved.
        return call.name == "inventory" or (source.is_file() != target.is_file())

    def review(item: Invocation) -> Wait | None:
        if item.call.name == "archive":
            return Wait(
                "confirm",
                "Archive notes.txt?",
                f"archive/notes.txt@{(source if source.exists() else target).stat().st_mtime_ns}",
            )
        return None

    def observe(event: Event) -> None:
        if event.kind in {"waiting", "tool_done", "end"}:
            print(
                event.task_id[:6],
                event.run_id[:6],
                event.step,
                event.kind,
                event.tool,
                event.status,
            )

    model = Offline()
    account = SharedBudget(Budget(rounds=6, tokens=30, tool_calls=2))
    assistant = Agent(
        model,
        (inventory, tool(archive, writes=True)),
        instructions="Organize only listed files.",
    )

    def bind(checkpoint: Checkpoint | None = None) -> AgentSession:
        return assistant.session(
            scope="demo",
            permit=permit,
            shared=account,
            review=review,
            on_event=observe,
            checkpoint=checkpoint,
        )

    session = bind()
    run = session.turn()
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
    # Only the example owns storage. The live account stays in this process.
    with closing(sqlite3.connect(folder / "claims.db")) as db:
        db.execute("CREATE TABLE pending (owner TEXT, id TEXT PRIMARY KEY, body TEXT)")
        with db:
            db.execute(
                "INSERT INTO pending VALUES (?,?,?)", ("demo", snapshot.id, stored)
            )
        session.discard()

        def claim(owner: str, key: str) -> bool:
            if owner != "demo":
                return False
            with db:
                return (
                    db.execute(
                        "DELETE FROM pending WHERE owner=? AND id=?", (owner, key)
                    ).rowcount
                    == 1
                )

        (body,) = db.execute("SELECT body FROM pending WHERE owner='demo'").fetchone()
        session = bind(Checkpoint.load(body, claim))
        assert not claim("demo", snapshot.id)

    try:
        await session.resume({confirmation.id: True})
    except ModelError as error:
        assert str(error) == "offline" and session.checkpoint
        assert not session.messages and len(receipts) == 1
        result = await session.resume(inference_only=True)
    else:
        raise AssertionError("Expected the simulated disconnect")
    assert result.tokens == 8 and target.is_file() and not source.exists()
    assert receipts == [result.writes[0].id]
    answer = await session.run("What changed?")
    assert answer.text == "Archived notes.txt" and account.calls == 2
    print(answer.text)


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        asyncio.run(organize(Path(root)))

"""Offline file organizer. The host owns the workspace, durable claims and delivery.

Run with python -I examples/organize.py after installation. See test_organize.py for
the process-crash driver. Use only the private synthetic directory made by fixture().
"""

import asyncio
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Literal
from uuid import uuid4

from yawn_agent import (
    Agent,
    AgentResult,
    AgentRun,
    Budget,
    Checkpoint,
    Invocation,
    ModelError,
    ModelRequest,
    Reply,
    SharedBudget,
    ToolCall,
    ToolContext,
    Wait,
    WriteReceipt,
    parse_arguments,
    tool,
)

NAMES = ("keep.txt", "notes.txt", "report.txt")
APPROVED = frozenset(NAMES[1:])
SCOPE = "demo:organizer"
LIMIT = Budget(rounds=5, tokens=20, tool_calls=4, seconds=30)


def fixture(folder: Path) -> None:
    (folder / "archive").mkdir()
    for name in NAMES:
        with (folder / name).open("x", encoding="utf-8") as out:
            out.write(f"synthetic {name}")


class Job:
    """One task per isolated fixture. No timeout-based takeover of live owners."""

    def __init__(
        self, db: sqlite3.Connection, notify: Callable[[str], None], scope: str = SCOPE
    ):
        self.db, self.notify, self.scope = db, notify, scope
        self.owner, self.cursor = uuid4().hex, ""
        db.execute("""CREATE TABLE IF NOT EXISTS job(
            scope TEXT PRIMARY KEY, owner TEXT, expires REAL,
            cursor TEXT, body TEXT, phase TEXT, reply TEXT, scout TEXT)""")

    def create(self, inventory: AgentResult) -> None:
        usage = json.dumps(
            {
                "rounds": inventory.rounds,
                "tokens": inventory.tokens,
                "attempts": inventory.attempts,
                "dispatched": inventory.dispatched,
            }
        )
        with self.db:
            self.db.execute(
                "INSERT INTO job VALUES(?,?,?,'','','active','',?)",
                (self.scope, self.owner, time() + 3600, usage),
            )

    def claim(self, previous: str = "") -> tuple[str, str, Checkpoint | None]:
        # Non-empty previous is supplied only after a supervisor joined the dead
        # process. Neither the model nor the incoming message chooses the owner.
        if previous == self.owner:
            raise ValueError("Already claimed")
        with self.db:
            updated = self.db.execute(
                "UPDATE job SET owner=? WHERE scope=? AND owner=? AND expires>?",
                (self.owner, self.scope, previous, time()),
            )
            if updated.rowcount != 1:
                raise ValueError("Unavailable job")
            self.cursor, phase, reply, body = self.db.execute(
                "SELECT cursor,phase,reply,body FROM job WHERE scope=?", (self.scope,)
            ).fetchone()
            state = Checkpoint.load(body, self._claimed) if body else None
            if phase == "active" and not state:
                raise ValueError("No recoverable job")
        self.notify("owned")
        return phase, reply, state

    def _claimed(self, scope: str, key: str) -> bool:
        return self.scope == scope and key == self.cursor and self.live()

    def clear(self) -> None:
        """Remove private job data on expiry or withdrawal. External moves remain."""
        with self.db:
            self.db.execute("DELETE FROM job WHERE scope=?", (self.scope,))

    def live(self) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM job WHERE scope=? AND owner=? AND cursor=? AND expires>?",
                (self.scope, self.owner, self.cursor, time()),
            ).fetchone()
            is not None
        )

    def update(self, changes: str, *args: object) -> None:
        with self.db:
            if (
                self.db.execute(
                    f"UPDATE job SET {changes} WHERE scope=? AND owner=? AND cursor=? AND expires>?",
                    (*args, self.scope, self.owner, self.cursor, time()),
                ).rowcount
                != 1
            ):
                raise ValueError("Superseded job")

    def save(self, state: Checkpoint) -> None:
        # This store is private to a generated fixture. Only the known synthetic
        # transcript is eligible, and no live parent/shared account can be rebuilt.
        body = state.dumps(
            lambda c: (
                c.scope == self.scope
                and not (c.parent_id or c.shared_id)
                and not any(m.media for m in c.history)
                and all(w.call.name == "archive" for w in c.writes)
            )
        )
        intent = state.writes and state.writes[-1].status == "unknown"
        if intent:
            self.notify("before_claim")
        self.update("body=?,cursor=?", body, state.id)
        self.cursor = state.id
        if intent:
            self.notify("claimed")

    def deliver(self, folder: Path, phase: str, reply: str) -> str:
        """The local manifest is the delivery endpoint and proof of receipt."""
        target = folder / "manifest.json"
        if phase == "active":
            self.update("phase='ready',reply=?,body=''", reply)
            phase = "ready"
            self.notify("ready")
        if phase == "ready":
            self.update("phase='sending'")
            with target.open("x", encoding="utf-8") as out:
                out.write(reply)
            self.notify("delivered")
        if not target.is_file() or target.read_text(encoding="utf-8") != reply:
            raise RuntimeError("Verify delivery before resending")
        self.update("phase='sent',owner=''")
        return reply


class Archive:
    """The target keeps evidence independent of the agent's job database."""

    def __init__(self, folder: Path, notify: Callable[[str], None]):
        self.folder, self.notify = folder, notify
        self.target = folder / "archive"
        self.journal = self.target / "operations.jsonl"

    def reference(self, name: str) -> str:
        src, dst = self.folder / name, self.target / name
        if (
            name not in NAMES
            or src.is_symlink()
            or dst.is_symlink()
            or src.is_file() == dst.is_file()
        ):
            raise ValueError("Verify the file before proceeding")
        path = src if src.is_file() else dst
        return f"archive/{name}@{path.stat().st_ino}:{sha256(path.read_bytes()).hexdigest()}"

    def review(self, item: Invocation) -> Wait:
        name = str(item.arguments["name"])
        return Wait("confirm", f"Move {name} → archive/{name}?", self.reference(name))

    def archive(
        self, name: Literal["keep.txt", "notes.txt", "report.txt"], ctx: ToolContext
    ) -> str:
        """Move a single approved file without overwriting a destination."""
        source, target = self.folder / name, self.target / name
        record = {
            "operation": ctx.operation_id,
            "name": name,
            "reference": self.reference(name),
        }
        with self.journal.open("a", encoding="utf-8") as log:

            def note(status: str) -> None:
                log.write(json.dumps({**record, "status": status}) + "\n")
                log.flush()
                os.fsync(log.fileno())

            note("dispatched")
            os.link(source, target)
            source.unlink()
            note("committed")
        self.notify("moved")
        return f"Archived {name}"

    def verify(
        self, receipt: WriteReceipt
    ) -> Literal["success", "not_executed", "unknown"]:
        name = str(parse_arguments(receipt.call.arguments)["name"])
        try:
            reference = self.reference(name)
        except (ValueError, OSError):
            return "unknown"
        if receipt.reference != reference:
            return "unknown"
        entries = (
            self.journal.read_text(encoding="utf-8").splitlines()
            if self.journal.exists()
            else []
        )
        records = [json.loads(line) for line in entries]
        matches = [r for r in records if r["operation"] == receipt.id]
        if not matches and (self.folder / name).is_file():
            return "not_executed"
        expected = {
            "operation": receipt.id,
            "reference": receipt.reference,
            "name": name,
            "status": "committed",
        }
        if expected in matches and (self.target / name).is_file():
            return "success"
        return "unknown"


class Offline:
    def __init__(self, *, fail: bool = False):
        self.fail, self.retry = fail, ""

    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if last.text == "Scan":
            return Reply(tool_calls=(ToolCall("scan", "inventory", "{}"),), tokens=1)
        if last.call_id == "scan":
            return Reply(last.text, tokens=1)
        if last.role == "user" or self.retry:
            files = [self.retry] if self.retry else json.loads(last.text)
            self.retry = ""
            return Reply(
                tool_calls=tuple(
                    ToolCall(uuid4().hex, "archive", json.dumps({"name": name}))
                    for name in files
                ),
                tokens=2,
            )
        if self.fail:
            raise ModelError("offline", tokens=1)
        return Reply("Archive checked", tokens=2)


async def scan(folder: Path) -> AgentResult:
    @tool
    def inventory() -> list[str]:
        """List only the fixture's plain files."""
        return sorted(
            p.name for p in folder.iterdir() if p.is_file() and p.name in NAMES
        )

    reader = Agent(Offline(), (inventory,))
    parent = AgentRun(reader, shared=SharedBudget(Budget(rounds=2, tool_calls=1)))
    child = parent.child(reader, allowed_tools=frozenset({"inventory"}))
    result = await child.run("Scan")
    assert result.reason == "stop" and json.loads(result.text) == list(NAMES)
    return result


async def organize(
    folder: Path,
    *,
    start: bool = False,
    previous: str = "",
    fail: bool = False,
    notify: Callable[[str], None] = print,
) -> str:
    """Only call with a trusted temporary folder. Approval choices are scripted."""
    with closing(sqlite3.connect(folder / "jobs.db")) as db:
        job = Job(db, notify)
        target = Archive(folder, notify)
        state = None
        inventory = await scan(folder) if start else None
        if inventory:
            job.create(inventory)
        else:
            phase, reply, state = job.claim(previous)
            if phase != "active":
                return job.deliver(folder, phase, reply)

        async def current() -> bool:
            return job.live()

        model = Offline(fail=fail)
        agent = Agent(
            model, (tool(target.archive, writes=True, version="move-v1"),), LIMIT
        )
        session = agent.session(
            scope=SCOPE,
            current=current,
            review=target.review,
            checkpoint=state,
            persist=job.save,
        )
        if inventory:
            result = await session.run(inventory.text)
        else:
            assert state
            if session.uncertain:
                receipt = state.writes[-1]
                outcome = target.verify(receipt)
                session.reconcile(receipt.id, outcome=outcome)
                if session.uncertain:
                    job.update("owner=''")
                    return f"Verify operation {receipt.id}"
                assert session.checkpoint
                job.save(session.checkpoint)
            # Only proven non-execution may generate a new proposal. Approval
            # still happens again and the original attempt stays charged.
            assert session.checkpoint
            for w in session.checkpoint.writes:
                if w.status == "not_executed" and target.verify(w) == "not_executed":
                    model.retry = str(parse_arguments(w.call.arguments)["name"])
            result = await session.resume(
                inference_only=not state.operations and not model.retry
            )
        while result.reason == "waiting":
            answers = {}
            for pending in result.waiting:
                name = str(parse_arguments(pending.call.arguments)["name"])
                notify(pending.wait.prompt)
                answers[pending.id] = name in APPROVED
            try:
                result = await session.resume(answers)
            except ModelError:
                job.update("owner=''")
                notify("model_failed")
                raise
        if result.reason != "stop":
            raise RuntimeError(f"Archive incomplete: {result.reason}")
        moved = {
            str(parse_arguments(w.call.arguments)["name"]): w.id
            for w in result.writes
            if w.status == "success" and target.verify(w) == "success"
        }
        if moved.keys() != APPROVED or not (folder / "keep.txt").is_file():
            raise RuntimeError("Verify archive before delivery")
        manifest = json.dumps(
            {
                "reply": result.text,
                "moved": moved,
                "kept": ["keep.txt"],
                "rounds": result.rounds,
                "tokens": result.tokens,
                "calls": result.calls,
                "proposals": result.proposals,
                "attempts": result.attempts,
                "scout": json.loads(
                    db.execute(
                        "SELECT scout FROM job WHERE scope=?", (SCOPE,)
                    ).fetchone()[0]
                ),
            },
            sort_keys=True,
        )
        return job.deliver(folder, "active", manifest)


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        workspace = Path(root)
        fixture(workspace)
        try:
            asyncio.run(organize(workspace, start=True, fail=True))
        except ModelError:
            print(asyncio.run(organize(workspace)))

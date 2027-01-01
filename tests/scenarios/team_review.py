"""Offline incident handoff. Run python -I tests/scenarios/team_review.py after installation.

Only the synthetic language model is scripted. Tools read private versioned
material, workers use separate conversations, and delivery is an exclusive write.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Literal
from uuid import uuid4

from yawn_agent import (
    Agent,
    AgentRun,
    Budget,
    Message,
    Model,
    ModelError,
    ModelRequest,
    Receipt,
    Reply,
    SessionState,
    SharedBudget,
    Structured,
    ToolCall,
    ToolOutput,
    WorkerPool,
    ready_tasks,
    run_team,
    tool,
)
from yawn_agent.results import Results

SCOPE = "offline/project-a"
Goal = Literal["summary", "log_only"]
SOURCES = ("log", "versions")
STEPS = {"log": (), "versions": (), "writer": SOURCES, "reviewer": ("writer",)}


@dataclass(frozen=True)
class Evidence:
    source: str
    revision: int
    line: int
    value: str


@dataclass(frozen=True)
class Report:
    goal: Goal
    evidence: list[Evidence]
    missing: list[str]


@dataclass(frozen=True)
class Review:
    decision: Literal["approve", "revise", "blocked"]


def issues(draft: object, expected: Report) -> list[str]:
    """Reject unknown fields and unverified evidence before crossing roles."""
    if not isinstance(draft, Report):
        return ["structure"]
    return [
        field
        for field in ("goal", "evidence", "missing")
        if getattr(draft, field) != getattr(expected, field)
    ]


class Source:
    """A version-qualified, non-transferable reader. Hand off only parsed facts."""

    def __init__(self, root: Path, name: str, revision: int, text: str):
        self.name, self.revision, self.active = name, revision, True
        self.store = Results(
            root / f"{name}-{revision}",
            owner=f"{SCOPE}/{name}",
            version=str(revision),
            expires=time() + 3600,
            allowed=lambda: self.active,
        )
        self.ref = self.store.save(text)

    def read(self) -> Evidence | None:
        key = "ERROR " if self.name == "log" else "RELEASE "
        rows = self.store.query(self.ref, keyword=key, limit=1)["lines"]
        if rows and (
            match := re.match(key + r"([A-Z0-9.]{1,20})(?:\s|$)", rows[0]["text"])
        ):
            return Evidence(self.name, self.revision, rows[0]["number"], match[1])
        return None


class Offline:
    """Each model sees only the input of its own role."""

    def __init__(self, role: str):
        self.role = role

    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if self.role == "lead":
            if last.role == "user":
                return proposal("compile_report", goal=last.text)
            if last.text in ("blocked", "delivered"):
                return Reply(last.text, tokens=1)
            return proposal("publish", goal=last.text)
        if self.role in SOURCES:
            if last.role == "tool":
                return Reply(last.text, tokens=1)
            return proposal("read_" + self.role)
        data = json.loads(last.text)
        if self.role == "writer":
            return Reply(
                json.dumps(
                    {
                        "goal": data["goal"],
                        "evidence": data["facts"],
                        "missing": data["missing"],
                    }
                ),
                tokens=1,
            )
        verdict = "revise" if data["errors"] else "approve"
        return Reply(json.dumps({"decision": verdict}), tokens=1)


def proposal(tool_name: str, **args: str) -> Reply:
    return Reply(
        tool_calls=(ToolCall(uuid4().hex, tool_name, json.dumps(args)),), tokens=1
    )


class Project:
    """The host owns source revisions, dependency policy, approval and delivery."""

    def __init__(self, folder: Path, pool: WorkerPool):
        self.folder, self.pool = folder, pool
        self.sources = {
            "log": Source(
                folder, "log", 1, "private-log\nERROR TIMEOUT discard-private-note\n"
            ),
            "versions": Source(folder, "versions", 1, "private-build\nRELEASE 1.4\n"),
        }
        self.goal: Goal = "summary"
        self.active = True
        self.facts: dict[str, Evidence | None] = {}
        self.approved: Report | None = None
        self.revisions = 0
        self.models: dict[str, Model] = {
            name: Offline(name) for name in (*STEPS, "lead")
        }
        self.account = SharedBudget(
            Budget(rounds=24, tool_calls=8, tokens=30, seconds=30)
        )
        self.readers = {
            "log": tool(self.read_log),
            "versions": tool(self.read_versions),
        }
        self.lead = AgentRun(
            Agent(
                self,
                (
                    *self.readers.values(),
                    tool(self.compile_report),
                    tool(self.publish, writes=True),
                ),
            ),
            SessionState([Message("user", "parent-private-memory")]),
            scope=SCOPE,
            current=self.current,
            shared=self.account,
        )

    async def current(self) -> bool:
        if not self.active:
            return False
        for source in self.sources.values():
            if not await source.store.current():
                return False
        return True

    async def complete(self, request: ModelRequest) -> Reply:
        # The coordinator never owns a worker slot while waiting for its team.
        async with self.pool.slot(SCOPE):
            return await self.models["lead"].complete(request)

    def correct(self, goal: Goal, *, scope: str) -> Receipt:
        receipt = self.lead.steer(goal, kind="correct", scope=scope)
        self.goal, self.approved = goal, None
        return receipt

    def update_version(self, text: str) -> None:
        old = self.sources["versions"]
        new = Source(self.folder, "versions", old.revision + 1, text)
        old.active = False
        self.sources["versions"] = new
        self.approved = None

    def read_log(self) -> Evidence | None:
        return self.sources["log"].read()

    def read_versions(self) -> Evidence | None:
        return self.sources["versions"].read()

    def expected(self) -> Report | None:
        """The incident log is mandatory. A release gap must be explicit."""
        if not self.facts.get("log"):
            return None
        evidence = []
        missing = []
        for role in SOURCES if self.goal == "summary" else ("log",):
            fact = self.facts.get(role)
            if fact is None:
                missing.append(role)
            elif fact != self.sources[role].read():
                return None
            else:
                evidence.append(fact)
        return Report(self.goal, evidence, missing)

    async def compile_report(self, goal: Goal) -> str:
        """Collect scoped facts, then revise only the draft, at most twice."""
        self.approved = None
        if goal != self.goal:
            return "blocked"
        active: set[str] = set()
        done: dict[str, object] = dict(self.facts)
        versions = {role: self.sources[role].revision for role in SOURCES}
        feedback: list[str] = []

        def claim() -> tuple[list[str], bool]:
            for role, source in self.sources.items():
                fact = self.facts.get(role)
                if versions[role] != source.revision or (
                    fact and fact.revision != source.revision
                ):
                    versions[role] = source.revision
                    self.facts.pop(role, None)
                    done.pop(role, None)
                    done.pop("writer", None)
                    done.pop("reviewer", None)
            if (
                goal != self.goal
                or "reviewer" in done
                or ("log" in done and not done["log"])
            ):
                return [], not active
            ready = ready_tasks(STEPS, completed=done.keys(), active=active)
            active.update(ready)
            return ready, False

        async def work(role: str) -> tuple[str, object]:
            model = self.models[role]
            if role in SOURCES:
                reader = self.readers[role]
                member = self.lead.child(
                    Agent(model, (reader,), output=Structured(Evidence, repairs=0)),
                    allowed_tools=frozenset({reader.spec.name}),
                )
                text = f"Check {role}. {role}-researcher-private"
            else:
                report = self.expected()
                if not report:
                    return role, None
                if role == "writer":
                    member = self.lead.child(
                        Agent(model, output=Structured(Report, repairs=0))
                    )
                    text = json.dumps(
                        {
                            "goal": goal,
                            "facts": [asdict(f) for f in report.evidence],
                            "missing": report.missing,
                            "revision": feedback,
                        }
                    )
                else:
                    member = self.lead.child(
                        Agent(model, output=Structured(Review, repairs=0))
                    )
                    draft = done["writer"]
                    text = json.dumps(
                        {
                            "errors": issues(draft, report),
                            "expected": asdict(report),
                        }
                    )
            async with self.pool.slot(SCOPE):
                try:
                    result = await member.run(text)
                except ModelError:
                    return role, None
            return role, result.value if result.reason == "stop" else None

        def settle(results: list[tuple[str, object]]) -> bool:
            nonlocal feedback
            for role, value in results:
                active.remove(role)
                if role in SOURCES:
                    if (
                        isinstance(value, Evidence)
                        and value != self.sources[role].read()
                    ):
                        value = None
                    self.facts[role] = value if isinstance(value, Evidence) else None
                if role == "reviewer":
                    draft = done.get("writer")
                    expected = self.expected()
                    if not expected:
                        continue
                    if not isinstance(value, Review) or value.decision == "blocked":
                        return False
                    if (
                        value.decision == "approve"
                        and isinstance(draft, Report)
                        and draft == expected
                    ):
                        self.approved = draft
                    elif self.revisions < 2:
                        self.revisions += 1
                        feedback = issues(draft, expected) or ["review"]
                        done.pop("writer")
                        continue
                    else:
                        return False
                done[role] = value
            return True

        complete = await run_team(claim, work, settle, current=self.current)
        return goal if complete and self.approved else "blocked"

    def publish(self, goal: Goal) -> ToolOutput:
        """Only the latest validated, authorized artifact may leave the project."""
        if (
            not self.active
            or goal != self.goal
            or not self.approved
            or self.approved != self.expected()
        ):
            return ToolOutput("blocked", status="denied")
        with (self.folder / "report.json").open("x", encoding="utf-8") as out:
            json.dump(asdict(self.approved), out, indent=2)
        return ToolOutput("delivered")


async def demo(folder: Path) -> None:
    project = Project(folder, WorkerPool(lambda: (1, 1)))
    result = await project.lead.run(project.goal)
    assert result.text == "delivered" and len(result.writes) == 1
    print((folder / "report.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    with TemporaryDirectory() as root:
        asyncio.run(demo(Path(root)))

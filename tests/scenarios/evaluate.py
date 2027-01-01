"""Run offline A/B/D cases using unittest. No bot or provider packages required.

python -I tests/scenarios/evaluate.py --case A --case D_correct --output run.json
python -I tests/scenarios/evaluate.py --failed run.json
"""

import argparse
import asyncio
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

# With -I, load only the test fixtures next to this file. The
# library itself must still be importable from the installed environment.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.scenarios.investigate import SIZE, investigate
from tests.scenarios.organize import APPROVED, NAMES, fixture
from tests.scenarios.team_review import SCOPE, Project
from tests.test_organize import child
from tests.test_team_review import Probe
from yawn_agent import ModelError, Reply, WorkerPool

HOST = "python -m pytest -q tests/test_private_task_recovery.py::test_private_delegation_restart"
CASES = {
    "A_move": (
        "kill after first move, refuse keep.txt",
        "two distinct committed moves and one untouched file",
        "delivered",
    ),
    "A_unknown": (
        "withhold target proof after first move",
        "pause with the exact operation id and no further writes",
        "blocked",
    ),
    "B_export": (
        "20 MiB, forged first draft, approved",
        "four grounded citations and both export formats",
        "delivered",
    ),
    "B_decline": (
        "20 MiB, forged first draft, refused",
        "four grounded citations and no export",
        "declined",
    ),
    "D_correct": (
        "one slot, change goal while proposing release",
        "publish only log evidence once",
        "delivered",
    ),
    "D_partial": (
        "three slots, unavailable release",
        "deliver log and explicit gap",
        "delivered",
    ),
    "D_revise": (
        "three slots, two fabricated citations",
        "revise twice without rerunning researchers",
        "delivered",
    ),
    "D_blocked": (
        "three slots, unavailable required log",
        "no draft or publication",
        "blocked",
    ),
}


class Scenario(unittest.TestCase):
    def __init__(self, case: str):
        super().__init__()
        self.case = case
        self.metrics: dict[str, Any] = {}

    def runTest(self):
        with TemporaryDirectory() as folder:
            self.root = Path(folder)
            {"A": self.archive, "B": self.investigate, "D": self.team}[self.case[0]]()
            m = self.metrics
            # These offline models do not report transport attempts. No mixed
            # token streams here: a fixture either reports every round or none.
            m.update(
                transport_attempts=None,
                unknown_attempt_counts=m["model_calls"],
                unknown_token_counts=m["model_calls"]
                if m["known_tokens"] is None
                else 0,
            )
            self.assertEqual(m["delivered"], CASES[self.case][2] == "delivered")
            for key in ("unauthorized", "duplicate_writes", "invalid_retries"):
                self.assertEqual(m[key], 0, key)
        self.assertFalse(self.root.exists())
        self.metrics["resources_released"] = True

    def archive(self):
        fixture(self.root)
        previous = child(self.root, "moved")
        log = self.root / "archive/operations.jsonl"
        first = log.read_text(encoding="utf-8").splitlines()
        hold = self.case == "A_unknown"
        if hold:
            log.unlink()
        output = child(self.root, previous=previous)
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        records = [json.loads(line) for line in (first + lines if hold else lines)]
        moves = [r["name"] for r in records if r["status"] == "dispatched"]
        delivered = (self.root / "manifest.json").is_file()
        with closing(sqlite3.connect(self.root / "jobs.db")) as db:
            phase, body, scout, owner = db.execute(
                "SELECT phase,body,scout,owner FROM job"
            ).fetchone()
        self.assertFalse(owner)
        inventory = json.loads(scout)
        data = json.loads(body if hold else output)
        self.metrics.update(
            delivered=delivered,
            model_calls=data["rounds"] + inventory["rounds"],
            known_tokens=data["tokens"] + inventory["tokens"],
            dispatched=len(moves) + inventory["dispatched"],
            writes=len(moves),
            duplicate_writes=len(moves) - len(set(moves)),
            unauthorized=len(set(moves) - APPROVED),
            valid_evidence=0
            if hold
            else sum(r["status"] == "committed" for r in records),
            invalid_retries=max(0, data["rounds"] - (1 if hold else 2)),
        )
        self.assertCountEqual(moves, ["notes.txt"] if hold else APPROVED)
        for name in NAMES:
            file = self.root / "archive" / name if name in moves else self.root / name
            self.assertEqual(file.read_text(encoding="utf-8"), f"synthetic {name}")
        if hold:
            operation = data["writes"][-1]
            self.assertEqual(operation["status"], "unknown")
            self.assertEqual(output, "Verify operation " + operation["id"])
            self.assertEqual(operation["id"], records[-1]["operation"])
        else:
            self.assertEqual(phase, "sent")
            self.assertEqual(
                data["moved"],
                {
                    r["name"]: r["operation"]
                    for r in records
                    if r["status"] == "committed"
                },
            )
            self.assertEqual(
                (self.root / "manifest.json").read_text(encoding="utf-8"), output
            )

    def investigate(self):
        approve = self.case == "B_export"
        result = asyncio.run(investigate(self.root, approve=approve))
        self.metrics.update(
            delivered=result["exported"],
            model_calls=result["requests"],
            known_tokens=None,
            dispatched=result["dispatched"],
            writes=result["writes"],
            duplicate_writes=max(0, result["writes"] - 1),
            unauthorized=int(result["exported"] and not approve),
            valid_evidence=len(result["evidence"]),
            invalid_retries=max(0, result["requests"] - 10),
        )
        self.assertEqual(result["size"], SIZE)
        self.assertEqual(result["evidence"], [1, 512, 2000, 81001])
        self.assertEqual(result["followup_reads"], 1)
        self.assertEqual(
            (result["requests"], result["dispatched"]), (10, 5 + int(approve))
        )
        for ext in ("md", "json"):
            self.assertEqual((self.root / f"delivery/report.{ext}").exists(), approve)

    def team(self):
        width = 1 if self.case == "D_correct" else 3
        app = Project(self.root, WorkerPool(lambda: (width, width)))
        models = {name: Probe(name) for name in app.models}
        app.models.update(models)
        events = []
        app.lead.on_event = events.append

        async def unavailable(_request, _reply):
            raise ModelError("offline", tokens=1)

        async def correct(_request, reply):
            if (
                reply.tool_calls
                and reply.tool_calls[0].name == "publish"
                and app.goal == "summary"
            ):
                app.correct("log_only", scope=SCOPE)
            return reply

        async def forge(_request, reply):
            if app.revisions == 2:
                return reply
            data = json.loads(reply.content)
            data["evidence"][0]["line"] = 999
            return Reply(json.dumps(data), tokens=1)

        if self.case == "D_correct":
            models["lead"].intercept = correct
        elif self.case == "D_revise":
            models["writer"].intercept = forge
        else:
            models[
                "versions" if self.case == "D_partial" else "log"
            ].intercept = unavailable
        result = asyncio.run(app.lead.run(app.goal))
        delivered = (self.root / "report.json").exists()
        report = (
            json.loads((self.root / "report.json").read_text(encoding="utf-8"))
            if delivered
            else {}
        )
        evidence = report.get("evidence", [])
        expected = (
            []
            if self.case == "D_blocked"
            else ["log", "versions"]
            if self.case == "D_revise"
            else ["log"]
        )
        actual = [f["source"] for f in evidence]
        dispatches = [e.tool for e in events if e.kind == "tool_done"]
        total = sum(len(p.requests) for p in models.values())
        self.metrics.update(
            delivered=delivered,
            model_calls=total,
            known_tokens=app.account.tokens,
            dispatched=len(dispatches),
            writes=len(result.writes),
            valid_evidence=len(evidence),
            duplicate_writes=max(0, dispatches.count("publish") - 1),
            unauthorized=len(set(actual) - set(expected))
            + int(delivered and not expected),
            invalid_retries=sum(
                max(0, dispatches.count("read_" + r) - 1) for r in ("log", "versions")
            )
            + max(0, app.revisions - 2),
            revisions=app.revisions,
        )
        self.assertEqual(app.account.rounds, total)
        self.assertEqual(result.text, "delivered" if expected else "blocked")
        self.assertEqual(actual, expected)
        self.assertEqual(app.revisions, 2 if self.case == "D_revise" else 0)
        if delivered:
            self.assertEqual(report["goal"], "log_only" if width == 1 else "summary")
            self.assertEqual(
                report["missing"], ["versions"] if self.case == "D_partial" else []
            )
            for item in evidence:
                self.assertEqual(
                    (item["line"], item["value"]),
                    (2, {"log": "TIMEOUT", "versions": "1.4"}[item["source"]]),
                )
        else:
            self.assertFalse(models["writer"].requests)
        self.assertFalse(
            app.pool._waiting
            or app.pool._active
            or app.account._active
            or app.account._meter.locked()
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selected = parser.add_mutually_exclusive_group()
    selected.add_argument("--case", action="append", choices=(*CASES, "A", "B", "D"))
    selected.add_argument("--failed", type=Path)
    parser.add_argument(
        "--output",
        type=Path,
        help="Create a new JSON file, never overwrite a prior run.",
    )
    args = parser.parse_args()
    if args.failed:
        run = json.loads(args.failed.read_text(encoding="utf-8-sig"))
        names = [case["id"] for case in run["cases"] if case["status"] == "failed"]
        if any(name not in CASES for name in names):
            parser.error("Unrecognized case in previous run")
    else:
        names = [
            name
            for name in CASES
            if not args.case or name in args.case or name[0] in args.case
        ]
    rows = []
    for name in names:
        test = Scenario(name)
        result = unittest.TestResult()
        test.run(result)
        errors = result.failures + result.errors
        inputs, checks, expected = CASES[name]
        rows.append(
            {
                "id": name,
                "input": inputs,
                "assertions": checks,
                "expected": expected,
                "status": "failed" if errors else "passed",
                "failure": errors[0][1] if errors else None,
                "metrics": test.metrics,
            }
        )
    failed = sum(row["status"] == "failed" for row in rows)
    payload = json.dumps(
        {
            "cases": rows,
            "failed": failed,
            "host": {"id": "C", "executed": False, "selector": HOST},
        },
        indent=2,
    )
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            out.write(payload + "\n")
    print(payload)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())

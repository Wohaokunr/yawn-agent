"""Static AgentRun dependency census. Run against any checkout from its root."""

import ast
import json
from collections import Counter
from pathlib import Path


def definition(file, name):
    tree = ast.parse(Path("src/yawn_agent", file + ".py").read_text("utf-8"))
    return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)


def slots(cls):
    return [
        n.target.id
        for n in cls.body
        if isinstance(n, ast.AnnAssign)
        and isinstance(n.target, ast.Name)
        and not ast.unparse(n.annotation).startswith("InitVar[")
    ]


def measure():
    cls = definition("agent", "AgentRun")
    fields = set(slots(cls))
    rows = {}
    for method in cls.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        read, write, calls = set(), set(), set()
        branches = 0
        exceptions = 0
        for n in ast.walk(method):
            if isinstance(
                n, (ast.If, ast.For, ast.While, ast.IfExp, ast.ExceptHandler)
            ):
                branches += 1
            if isinstance(n, ast.BoolOp):
                branches += len(n.values) - 1
            if isinstance(n, ast.comprehension):
                branches += 1 + len(n.ifs)
            if isinstance(n, (ast.Raise, ast.ExceptHandler, ast.Try)):
                exceptions += 1
            if (
                isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name)
                and n.value.id == "self"
            ):
                if n.attr in fields:
                    (read if isinstance(n.ctx, ast.Load) else write).add(n.attr)
                else:
                    calls.add(n.attr)
            if isinstance(
                n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete, ast.Call)
            ):
                targets = (
                    n.targets
                    if isinstance(n, (ast.Assign, ast.Delete))
                    else [n.func.value]
                    if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr
                    in {
                        "extend",
                        "append",
                        "update",
                        "clear",
                        "pop",
                        "add",
                        "settle",
                        "_commit",
                    }
                    else []
                    if isinstance(n, ast.Call)
                    else [n.target]
                )
                for t in targets:
                    if isinstance(t, (ast.Attribute, ast.Subscript)) and ast.unparse(
                        t
                    ).startswith("self."):
                        write.add(ast.unparse(t).split(".")[1].split("[")[0])
        rows[method.name] = {
            "line": method.lineno,
            "cc": branches + 1,
            "exceptions": exceptions,
            "read": sorted(read),
            "write": sorted(write),
            "calls": sorted(calls),
        }
    for row in rows.values():
        row["calls"] = sorted(set(row["calls"]) & rows.keys())

    def path(key, start):
        return [key] + max(
            (path(k, start | {key}) for k in rows[key]["calls"] if k not in start),
            key=len,
            default=[],
        )

    nested = {
        c: slots(definition(f, c))
        for f, c in (
            ("budget", "_Usage"),
            ("batch", "Batch"),
            ("checkpoint", "Checkpoint"),
            ("session", "AgentSession"),
        )
    }
    users = Counter(k for row in rows.values() for k in set(row["read"] + row["write"]))
    return {
        "fields": len(fields),
        "field_names": sorted(fields),
        "method_count": len(rows),
        "cc": sum(r["cc"] for r in rows.values()),
        "depth_path": max((path(k, set()) for k in rows), key=len),
        "users": dict(sorted(users.items())),
        "nested": nested,
        "methods": rows,
    }


if __name__ == "__main__":
    print(json.dumps(measure(), indent=2))

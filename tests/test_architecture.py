"""Protect dependency direction without imposing size or naming quotas."""

import ast
import sys
from graphlib import TopologicalSorter
from pathlib import Path
from unittest import TestCase


class Architecture(TestCase):
    def test_core_boundaries(self):
        graph = TopologicalSorter()
        core = Path(__file__).resolve().parents[1] / "src" / "yawn_agent"
        for path in core.glob("*.py"):
            module = path.stem
            tree = ast.parse(path.read_text("utf-8"))
            typed = {
                child
                for guard in ast.walk(tree)
                if isinstance(guard, ast.If)
                and ast.unparse(guard.test) == "TYPE_CHECKING"
                for branch in guard.body
                for child in ast.walk(branch)
            }
            for node in ast.walk(tree):
                where = f"{path.name}:{getattr(node, 'lineno', 0)}"
                if isinstance(node, ast.ImportFrom) and node.level:
                    dep = node.module
                    if node not in typed:
                        graph.add(module, dep)
                    if module in {"budget", "tools", "model", "engine", "batch"}:
                        self.assertNotIn(dep, {"agent", "team", "collaboration"}, where)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = (
                        [node.module]
                        if isinstance(node, ast.ImportFrom)
                        else [alias.name for alias in node.names]
                    )
                    for name in names:
                        self.assertIn(
                            name.split(".")[0], sys.stdlib_module_names, where
                        )
                elif isinstance(node, ast.Attribute):
                    if node.attr in {"args", "keywords"}:
                        self.assertNotIn("_factory", ast.unparse(node.value), where)
                    if module in {"team", "collaboration"}:
                        self.assertNotIn(
                            node.attr,
                            {
                                "_start",
                                "_delivered",
                                "_running",
                                "_epoch",
                                "_draft",
                                "_decision",
                                "_seat",
                                "_commit",
                                "_invalidate",
                            },
                            where,
                        )
        graph.prepare()

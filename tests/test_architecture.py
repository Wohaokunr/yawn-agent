"""Protect dependency direction without imposing size or naming quotas."""

import ast
import subprocess
import sys
from graphlib import TopologicalSorter
from pathlib import Path
from unittest import TestCase


class Architecture(TestCase):
    def test_core_boundaries(self):
        graph = TopologicalSorter()
        core = Path(__file__).resolve().parents[1] / "src" / "yawn_agent"
        for path in core.rglob("*.py"):
            folder = path.parent.relative_to(core).parts
            module = ".".join((*folder, path.stem)).removesuffix(".__init__")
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
                    package = folder[: len(folder) + 1 - node.level]
                    dep = ".".join((*package, node.module or ""))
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
                        if folder == ("integrations",) and name == "yawn_inference":
                            continue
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

    def test_custom_model_in_isolated_core(self):
        source = Path(__file__).resolve().parents[1] / "src"
        subprocess.run(
            [
                sys.executable,
                "-IS",
                "-c",
                """
import asyncio
import sys
sys.path.insert(0, sys.argv[1])
from yawn_agent import Agent, Reply

class Custom:
    async def complete(self, request):
        return Reply("ready")

assert asyncio.run(Agent(Custom()).run("test")).text == "ready"
assert not {"yawn_inference", "openai", "httpx", "httpx2", "anyio"} & sys.modules.keys()
""",
                str(source),
            ],
            check=True,
        )

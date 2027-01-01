"""Exercise the deterministic inputs separately from the online example CLIs."""

import io
import json
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from examples.roundtable import research, workshop
from examples.town import study
from tests.scenarios.roundtable import Research, Tabletop
from tests.scenarios.town import Offline


class Scenarios(unittest.IsolatedAsyncioTestCase):
    async def test_directed_review_and_restricted_research(self):
        output = io.StringIO()
        with redirect_stdout(output):
            await workshop(Tabletop(), "4 防守", once=True)
            await research(Research(), "探索")
        self.assertIn("用时 3/4 天", output.getvalue())
        self.assertIn("潜入沉船", output.getvalue())

    async def test_forest_saved_replay_and_resume(self):
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            args = Namespace(
                resume=None,
                replay=None,
                mode="both",
                seeds=[42],
                calls=200,
                tools=1,
                tokens=None,
                steps=1,
                out=Path(folder),
                resident=None,
                step=None,
                event=None,
            )
            await study(args, Offline(42), model_name="sampler")
            summary = json.loads((args.out / "summary.json").read_text("utf8"))
            self.assertEqual(len(summary), 2)
            for row in summary:
                args.replay = args.out / row["log"]
                await study(args, None)
            args.resume, args.replay = args.replay, None
            await study(args, Offline(42), model_name="sampler")
            self.assertTrue((args.out / "42-talk-2.json").is_file())

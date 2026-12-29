"""Compare two installed wheels. Run with baseline and candidate Python paths."""

from __future__ import annotations

import argparse
import asyncio
import json
import runpy
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns

HERE = Path(__file__).resolve()
COLD = "from time import perf_counter_ns as now; t=now(); import yawn_agent; print((now()-t)/1e6)"


async def sample() -> dict:
    import yawn_agent

    history = runpy.run_path(str(HERE.with_name("measure_history.py")))
    stream = runpy.run_path(str(HERE.with_name("measure_stream.py")))
    recovery = runpy.run_path(str(HERE.with_name("measure_recovery.py")))
    agent = yawn_agent.Agent(history["Offline"]())
    # Reuse the same agent but give each synthetic request an independent session.
    start = perf_counter_ns()
    for _ in range(500):
        result = await agent.session().run("hello")
        assert result.text == "ok" and result.rounds == 1
    chat = (perf_counter_ns() - start) / 1e6
    start = perf_counter_ns()
    retained = await history["measure"](32768)
    elapsed = (perf_counter_ns() - start) / 1e6
    start = perf_counter_ns()
    events = await stream["measure"]()
    drain = (perf_counter_ns() - start) / 1e6
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        await recovery["measure"](root, 1024, False, False)
        start = perf_counter_ns()
        verified = await recovery["measure"](root, 1024, False, True)
        resume = (perf_counter_ns() - start) / 1e6
        assert verified["verified"]
    assert len(asyncio.all_tasks()) == 1
    return {
        "chat500_ms": chat,
        "history200_ms": elapsed,
        "stream10000_ms": drain,
        "resume_ms": resume,
        **retained,
        **events,
        "module": yawn_agent.__file__,
        "python": sys.version,
    }


def compare(interpreters: list[Path], samples: int) -> None:
    """Alternate the order and exclude one complete warm-up pair."""
    runs: dict[Path, list[dict]] = {path: [] for path in interpreters}
    for i in range(1 + samples):
        for python in interpreters[:: 1 if i % 2 == 0 else -1]:
            cmd = [str(python), "-I"]
            cold = float(subprocess.check_output([*cmd, "-c", COLD]))
            row = json.loads(subprocess.check_output([*cmd, str(HERE), "--sample"]))
            if i:
                runs[python].append({"cold_ms": cold, **row})
    assert len({row["python"] for rows in runs.values() for row in rows}) == 1
    for python, rows in runs.items():
        metrics = {}
        for key, value in rows[0].items():
            values = [row[key] for row in rows]
            if key.endswith("_ms") or key == "peak_bytes":
                metrics[key] = [round(x, 3) for x in values]
                metrics[key + "_median"] = round(statistics.median(values), 3)
            else:
                assert all(v == value for v in values)
                metrics[key] = value
        print(
            json.dumps(
                {"interpreter": str(python), "warmup": 1, "samples": samples, **metrics}
            )
        )


if __name__ == "__main__":
    if sys.argv[1:] == ["--sample"]:
        print(json.dumps(asyncio.run(sample())))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("python", nargs=2, type=Path)
        parser.add_argument("--samples", type=int, default=5)
        args = parser.parse_args()
        if args.samples < 1 or len(set(args.python)) != 2:
            parser.error("Choose two distinct Python paths and at least one sample")
        compare(args.python, args.samples)

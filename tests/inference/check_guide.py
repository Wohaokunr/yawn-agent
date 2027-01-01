"""Execute the reviewed online recipes with the SDK and a fixed local transport."""

import io
import os
import re
import runpy
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def block_network(event, args):
    if event == "socket.connect" and args[1][0] not in {"::1", "127.0.0.1"}:
        raise AssertionError("Documentation tests cannot use the network")


def main():
    sys.addaudithook(block_network)
    os.environ["OPENAI_API_KEY"] = "documentation-test"
    sys.path[:0] = [str(ROOT / "src"), str(ROOT), sys.argv[1]]
    from tests.inference.test_responses import call, responses

    answers = {
        0: ["你好"],
        1: ["你好"],
        2: ["The library opens at nine this Saturday."],
        3: [[call("count_fruit", tree_id=2)], "7"],
        4: ["你好，小明", "小明"],
        5: ["2 号树"],
        6: [[call("pick_fruit", tree_id=2, amount=4)], "已采摘"],
        7: ['{"tree_id":2,"amount":4}'],
        8: ["果园里", "天黑了"],
        9: [[call("stock")], "10"],
        10: ["帮助果树结果"],
        11: [
            [call("ask_team", tasks=[{"to": "reviewer", "task": "审稿"}])],
            "修改",
            "定稿",
        ],
        12: ['{"action":"pick","target":"2/4"}'],
        13: ["标题"],
        14: [[call("reserve")], "已预订"],
        15: ["欢迎"],
        16: ["你好", "早上好"],
    }
    guide = (ROOT / "docs/guide/README.md").read_text("utf8")
    chapters = re.split(r"(?m)^## ", guide)[1:]
    assert [int(c.split()[0]) for c in chapters] == list(range(1, 18))
    pages = [(ROOT / "README.md").read_text("utf8"), *chapters]
    for index, page in enumerate(pages):
        blocks = re.findall(r"^```python\n(.*?)^```", page, re.MULTILINE | re.DOTALL)
        if index == 17:
            assert not blocks
            continue
        (code,) = blocks
        with (
            TemporaryDirectory() as folder,
            patch("builtins.input", return_value="y"),
            redirect_stdout(io.StringIO()),
            responses(*answers[index]) as sent,
        ):
            script = Path(folder) / f"guide_{index}.py"
            script.write_text(code, encoding="utf8")
            namespace = runpy.run_path(str(script), run_name="__main__")
        if index == 4:
            assert "我叫小明" in str(sent[-1]["input"])
        elif index == 6:
            assert (
                namespace["trees"] == {1: 3, 2: 3}
                and namespace["resident"]["hunger"] == 0
            )
        elif index == 8:
            assert all(r["stream"] for r in sent)
        elif index == 12:
            assert namespace["town"].state["trees"]["2"] == 3
        elif index == 14:
            assert namespace["seats"] == {"A1"}

    print(f"{len(answers)} online recipes passed with local HTTP fixtures (no network)")


if __name__ == "__main__":
    main()

"""Deterministic players for game recovery and performance tests."""

import json
import random
import re
from collections import Counter

from yawn_agent import ModelRequest, Reply


class Offline:
    """只读取当前玩家所见。用公开指认、反驳和查验结果模拟一桌玩家。"""

    def __init__(self, seed: int):
        self.seed = seed

    async def complete(self, request: ModelRequest) -> Reply:
        # 结构修正时末条可能是校验提示，找到最近的裁判数据。
        notices = [m.text for m in request.messages if m.role == "user"]
        view = next(json.loads(row) for row in reversed(notices) if row.startswith("{"))
        phase, me = view["阶段"], view["座位"]
        allies = view.get("狼队", [])
        checks = {int(i): team for i, team in view.get("查验", {}).items()}
        suspects = {int(i): j for i, j in view["今日指认"].items()}
        options = [
            i for i in view["候选"] if i not in allies and checks.get(i) != "好人"
        ] or view["候选"]
        votes = Counter(suspects.values())
        rng = random.Random(f"{self.seed}/{me}/{view['第几天']}/{phase}")
        rng.shuffle(options)
        # 只相信裁判的票型行。“某人说自己是预言家”不算发言者跳身份。
        ballots = [
            (int(a), int(b))
            for row in notices
            if row.startswith("投票　")
            for a, b in re.findall(r"(\d+)→(\d+)", row.splitlines()[0])
        ]
        previous, record = dict(ballots), Counter(ballots)
        claims = {
            int(m[1]): int(m[2])
            for row in notices
            if (m := re.match(r"(\d+) 号质疑 (\d+) 号　我(?:是|跳)预言家", row))
        }
        target = options[0]
        speech = ""
        if phase in ("袭击", "守护"):
            target = next((i for i in options if i in claims), target)
        if phase == "袭击" and len(allies) > 1:
            for row in reversed(notices):
                if offer := re.match(r"狼队私信：\d+ 号提议袭击 (\d+) 号", row):
                    if int(offer[1]) in options:
                        target = int(offer[1])
                    break
        if phase in ("发言", "投票"):
            # 跟票者也可能被怀疑。平分时沿用事先洗好的顺序。
            def score(i: int) -> int:
                follows = votes[suspects.get(i, 0)] >= 2
                return (
                    20 * (checks.get(i) == "狼人")
                    + 2 * (previous.get(i) == me)
                    + (record[i, me] >= 2)
                    + 4 * (checks.get(claims.get(i, 0)) == "好人")
                    + (previous.get(me) == i)
                    + 3 * (claims.get(i) == me)
                    + 2 * (i in claims and len(claims) > 1)
                    + min(2, votes[i])
                    + 2 * (suspects.get(i) == me)
                    + 2 * (suspects.get(me) == i)
                    + 3 * (follows and me in (3, 5, 6))
                    + (phase == "发言" and i == options[0])
                )

            target = max(options, key=score)
        if phase == "发言":
            if checks.get(target) == "狼人":
                speech = f"我是预言家，验到 {target} 号是狼，今天请跟我投。"
            elif checks.get(claims.get(target, 0)) == "好人":
                speech = f"{target} 号，你报的查杀和我的查验矛盾。请解释 {claims[target]} 号的身份。"
            elif record[target, me] >= 2:
                speech = f"{target} 号，你已经投过我 {record[target, me]} 次了，哪句发言让你坚持这个判断？"
            elif previous.get(target) == me:
                speech = f"{target} 号上轮投我，今天有什么新的证据？"
            elif target in claims and len(claims) > 1:
                speech = f"{target} 号和别人都报了预言家，请按顺序说出查验。"
            elif suspects.get(target) == me:
                speech = f"{target} 号，你点我的依据是什么？别只报个号码。"
            elif allies and not votes[target]:
                speech = f"我跳预言家，昨晚查了 {target} 号，是狼。"
            elif target in suspects and votes[suspects[target]] >= 2:
                speech = f"好几个人都点了 {suspects[target]} 号，{target} 号能给个独立理由吗？"
            elif votes[target]:
                first = next(i for i, j in suspects.items() if j == target)
                speech = rng.choice(
                    (
                        f"我也怀疑 {target} 号，想听听你怎么回应 {first} 号。",
                        f"先记下 {first} 号和 {target} 号的对立关系，看他们最后怎么投。",
                        f"先给 {target} 号压力票。如果你是好人，想把票改给谁？",
                    )
                )
            else:
                speech = f"先听 {target} 号说说，你觉得谁最值得守？"
        return Reply(
            json.dumps({"target": target, "speech": speech}, ensure_ascii=False)
        )

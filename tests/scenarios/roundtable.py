"""Deterministic workshop and delegation fixtures."""

import json
import re

from examples.roundtable import DAYS, PLANS
from yawn_agent import ModelRequest, Reply, ToolCall

PLAYER = {
    "架炮守堤": ("潮汐发电", "能不能让我在给炮台充电和给水闸供电之间做选择？"),
    "潜入沉船": ("标记退路", "如果涨潮会淹掉来路，我能不能留下浮标，赌一把再搜一间？"),
    "铺设矿轨": ("手动扳道", "矿车快到岔口时，能不能临时把矿石送去修堤？"),
}


class Tabletop:
    """同一个 Model 接口，用可复现的报价和投票演示消息如何影响决策。"""

    async def complete(self, request: ModelRequest) -> Reply:
        note = json.loads(request.messages[-1].text)
        step = note["阶段"]
        if step == "提案":
            focus = note["要求"].split()[-1]
            return Reply(" + ".join(PLANS[focus]))
        if step == "玩家":
            main = note["提案"].split()[0]
            vote, question = PLAYER[main]
            previous = request.messages[-2]
            if previous.role == "assistant" and vote in previous.text:
                return Reply(f"上次我提的{vote}，这轮能排进去吗？")
            return Reply(f"我想保留{vote}。{question}")
        if step == "程序":
            features = note["提案"].split(" + ")
            estimate = "，".join(f"{name} {DAYS[name]}天" for name in features)
            total = sum(DAYS[name] for name in features)
            over = total - int(note["要求"].split()[0])
            advice = f"需要砍掉 {over} 天的工作量。" if over > 0 else "排得下。"
            return Reply(f"{estimate}，合计 {total} 天。{advice}")

        # 定稿时，策划从自己的会话找回原案，只接收两份新评审。
        main, *extras = request.messages[-2].text.split(" + ")
        days = int(note["要求"].split()[0])
        costs = {k: int(v) for k, v in re.findall(r"(\w+) (\d+)天", note["程序"])}
        vote = next(name for name in extras if name in note["玩家"])
        if costs[main] > days:
            return Reply(f"仅做{main}就要 {costs[main]} 天。预算不足，暂不开工。")
        chosen = [main]
        used = costs[main]
        for name in sorted(extras, key=lambda name: name != vote):
            if used + costs[name] <= days:
                chosen.append(name)
                used += costs[name]
        cut = "、".join(name for name in extras if name not in chosen)
        decision = "按玩家的建议做" if vote in chosen else "工期不够，先保住核心玩法"
        return Reply(
            f"{decision}。{' + '.join(chosen)}，用时 {used}/{days} 天。"
            + (f"延期做{cut}。" if cut else "")
        )


class Research:
    """离线模拟研究员调工具查工期，撰稿人只能使用交接的工期。"""

    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if last.role == "tool":
            return Reply(last.text)
        if request.tools:
            args = json.dumps({"feature": last.text}, ensure_ascii=False)
            return Reply(tool_calls=(ToolCall("cost", "estimate", args),))
        feature, days = json.loads(last.text)
        return Reply(f"本轮优先做「{feature}」，预计占用 {days} 人天。")

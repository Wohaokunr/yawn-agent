"""《退潮前》三人策划会。python roundtable.py "4 防守"

输入 5 看团队怎样调整排期，输入 4 探索改方向，直接回车结束。
python roundtable.py --research 探索
python roundtable.py --live "给一款双人合作游戏设计第一关" --once

默认离线运行，只需 yawn-agent。加 --live 后可输入任意议题，需要安装
yawn-agent-inference 并设置 YAWN_DEMO_MODEL、YAWN_DEMO_URL、YAWN_DEMO_KEY。
URL 为兼容 Chat Completions 的接口根地址，例如 http://127.0.0.1:8000/v1。
"""

import argparse
import asyncio
import json
import os
import re

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Budget,
    Model,
    ModelError,
    ModelRequest,
    Reply,
    SharedBudget,
    ToolCall,
    WorkerPool,
    ready_tasks,
    run_team,
    tool,
)

ROLES = {
    "策划": "提案时描述玩家的选择。定稿时逐一回应两位评审，明确保留、舍弃和原因。",
    "玩家": "从提案里挑一个实际操作，指出哪里可能无聊，向策划提一个具体问题。",
    "程序": "根据提案估算工作量，指出最贵的部分，给出能按期完成的改法。",
}
STEPS = {"提案": (), "玩家": ("提案",), "程序": ("提案",), "定稿": ("玩家", "程序")}
SPEAKERS = {
    "提案": "策划 · 提案",
    "玩家": "玩家 → 策划",
    "程序": "程序 → 策划",
    "定稿": "策划 · 定稿",
}


async def discuss(team: dict[str, AgentSession], requirement: str) -> None:
    """两人并行评审同一份提案。两份意见到齐后，策划在原会话中定稿。"""
    replies: dict[str, str] = {}
    claimed: set[str] = set()

    async def current() -> bool:
        return True  # 本地讨论由 Ctrl+C 取消，无需外部授权复核。

    async def work(step: str) -> tuple[str, str]:
        role = "策划" if step in ("提案", "定稿") else step
        note = {
            "阶段": step,
            "要求": requirement,
            **{k: replies[k] for k in STEPS[step]},
        }
        result = await team[role].run(json.dumps(note, ensure_ascii=False))
        if result.reason != "stop":
            raise ModelError(f"{step}未完成，原因是 {result.reason}")
        return step, result.text

    def claim() -> tuple[list[str], bool]:
        ready = ready_tasks(STEPS, completed=replies.keys(), active=claimed)
        claimed.update(ready)
        return ready, len(replies) == len(STEPS)

    def settle(results: list[tuple[str, str]]) -> bool:
        for step, text in results:
            replies[step] = text
            print(f"  {SPEAKERS[step]}  {text}", flush=True)
        return True

    print(f"\n制作人  {requirement}", flush=True)
    if not await run_team(claim, work, settle, current=current):
        raise SystemExit("讨论中断")


async def workshop(model: Model, requirement: str, *, once: bool) -> None:
    team: dict[str, AgentSession] = {}
    for name, role in ROLES.items():
        prompt = f"你是游戏{name}。{role}结合之前的讨论，用中文发言，不超过100字。"
        agent = Agent(model, instructions=prompt, budget=Budget(rounds=1, seconds=90))
        team[name] = agent.session()

    focus = "防守"
    while requirement:
        if isinstance(model, Tabletop):
            match = re.fullmatch(r"([1-9])(?:\s*(防守|探索|生产))?", requirement)
            if not match:
                print("请输入天数和方向，例如 4 探索。也可以只输入天数。")
                if once:
                    raise SystemExit(2)
            else:
                focus = match[2] or focus
                await discuss(team, f"{match[1]} {focus}")
        else:
            await discuss(team, requirement)
        if once:
            return
        try:
            requirement = input("\n追加要求，回车结束 > ").strip()
        except EOFError:
            return


# 离线模型用这套桌游规则代替语言模型。每行依次是主玩法和两个候选配套玩法。
PLANS = {
    "防守": ("架炮守堤", "潮汐发电", "回收弹壳"),
    "探索": ("潜入沉船", "打捞吊机", "标记退路"),
    "生产": ("铺设矿轨", "自动分拣", "手动扳道"),
}
DAYS = {
    "架炮守堤": 2,
    "潜入沉船": 2,
    "铺设矿轨": 3,
    "潮汐发电": 3,
    "打捞吊机": 3,
    "自动分拣": 2,
    "回收弹壳": 1,
    "标记退路": 1,
    "手动扳道": 1,
}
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


async def research(focus: str) -> None:
    feature = PLANS[focus][0]

    @tool
    def estimate(feature: str) -> int:
        """检索已授权玩法的开发工期。"""
        return DAYS[feature]

    agent = Agent(Research(), (estimate.restrict(feature=[feature]),))
    account = SharedBudget(Budget(rounds=3, tool_calls=1))
    lead = AgentRun(agent, shared=account)
    researcher = lead.child(agent, allowed_tools=frozenset({"estimate"}))
    writer = lead.child(agent)
    pool = WorkerPool(lambda: (1, 1))
    # 负责人等待时不占工作名额。两名成员各用自己的会话。
    async with pool.slot("workshop"):
        result = await researcher.run(feature)
    if result.reason != "stop" or result.text != str(DAYS[feature]):
        raise ModelError("研究结果未通过核验")
    # 只传核实过的玩法和天数，不转发模型原文、历史或工具权限。
    facts = json.dumps([feature, int(result.text)], ensure_ascii=False)
    async with pool.slot("workshop"):
        draft = await writer.run(facts)
    if draft.reason != "stop":
        raise ModelError(f"撰稿中止，原因是 {draft.reason}")
    print(draft.text)


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "requirement", nargs="?", help="离线示例为 '4 防守'，联网时可自由提问"
    )
    parser.add_argument("--once", action="store_true", help="讨论一轮后退出")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--research", nargs="?", const="防守", choices=PLANS, help="演示受限检索和撰稿"
    )
    modes.add_argument(
        "--live", action="store_true", help="通过 YawnInference 调用语言模型"
    )
    args = parser.parse_args()
    if args.research:
        await research(args.research)
        return
    if not args.live:
        print(
            "《退潮前》离线规则演示  |  1 到 9 天 + 防守 / 探索 / 生产，单输数字只改工期。"
        )
        await workshop(Tabletop(), args.requirement or "4 防守", once=args.once)
        return

    try:
        from yawn_agent_inference import InferenceModel
        from yawn_inference import Client, Route

        route = Route(
            os.environ["YAWN_DEMO_MODEL"],
            os.environ["YAWN_DEMO_URL"],
            os.environ["YAWN_DEMO_KEY"],
        )
    except ModuleNotFoundError as error:
        parser.error(f"缺少 {error.name}，请安装 yawn-agent-inference 及其依赖。")
    except KeyError as error:
        parser.error(f"请先设置环境变量 {error.args[0]}")
    topic = args.requirement or "为《退潮前》设计一个潮汐防守玩法，只有4人天。"
    async with Client({"default": route}) as client:
        await workshop(InferenceModel(client), topic, once=args.once)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ModelError as error:
        raise SystemExit(f"推理失败，原因是 {error}") from None
    except asyncio.TimeoutError:
        raise SystemExit("讨论超时") from None
    except KeyboardInterrupt:
        pass

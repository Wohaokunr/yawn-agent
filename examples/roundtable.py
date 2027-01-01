"""《退潮前》三人策划会。每轮含一次提案、两次评审和一次定稿。

python examples/roundtable.py "设计一个双人合作游戏的第一关" --once
python examples/roundtable.py --research 探索
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import TYPE_CHECKING

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Budget,
    Model,
    ModelError,
    SessionGroup,
    SharedBudget,
    WorkerPool,
    tool,
)

if TYPE_CHECKING:
    from yawn_inference import Route

ROLES = {
    "策划": "提案时描述玩家的选择。定稿时逐一回应两位评审，明确保留、舍弃和原因。",
    "玩家": "从提案里挑一个实际操作，指出哪里可能无聊，向策划提一个具体问题。",
    "程序": "根据提案估算工作量，指出最贵的部分，给出能按期完成的改法。",
}
SPEAKERS = {
    "提案": "策划 · 提案",
    "玩家": "玩家 → 策划",
    "程序": "程序 → 策划",
    "定稿": "策划 · 定稿",
}


async def discuss(team: SessionGroup[str], requirement: str) -> None:
    """两人独立评审，只有策划收到两份意见。"""

    def prompt(step: str, **facts: str) -> str:
        return json.dumps(
            {"阶段": step, "要求": requirement, **facts}, ensure_ascii=False
        )

    def publish(step, reply):
        if reply.reason != "stop":
            raise ModelError(f"{step}未完成，原因是 {reply.reason}")
        print(f"  {SPEAKERS[step]}  {reply.text}", flush=True)
        return reply.text

    print(f"\n制作人  {requirement}", flush=True)
    lead = team["策划"]
    proposal = publish("提案", await lead.run(prompt("提案")))
    replies = await team.collect(
        {role: prompt(role, 提案=proposal) for role in ("玩家", "程序")}
    )
    reviews = {role: publish(role, reply) for role, reply in replies.items()}
    publish("定稿", await lead.run(prompt("定稿", **reviews)))


async def workshop(model: Model | Route, requirement: str, *, once: bool) -> None:
    sessions: dict[str, AgentSession] = {}
    for name, role in ROLES.items():
        prompt = f"你是游戏{name}。{role}结合之前的讨论，用中文发言，不超过100字。"
        agent = Agent(model, instructions=prompt, budget=Budget(rounds=1, seconds=90))
        sessions[name] = agent.session(scope=name)
    team = SessionGroup(sessions)

    while requirement:
        await discuss(team, requirement)
        if once:
            return
        try:
            requirement = input("\n追加要求，回车结束 > ").strip()
        except EOFError:
            return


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


async def research(model: Model | Route, focus: str) -> None:
    feature = PLANS[focus][0]

    @tool
    def estimate(feature: str) -> int:
        """检索已授权玩法的开发工期。"""
        return DAYS[feature]

    agent = Agent(
        model=model,
        tools=[estimate.restrict(feature=[feature])],
        instructions="调用 estimate 核实工期，只输出一个整数。",
    )
    account = SharedBudget(Budget(rounds=3, tool_calls=1))
    lead = AgentRun(agent, shared=account)
    researcher = lead.child(agent, allowed_tools=frozenset({"estimate"}))
    writer = lead.child(Agent(instructions="把给出的玩法名称和天数写成一句排期建议。"))
    pool = WorkerPool(lambda: (1, 1))
    # 负责人等待时不占工作名额。两名成员各用自己的会话。
    async with pool.slot("workshop"):
        result = await researcher.run(feature)
    if (
        not result.completed
        or result.dispatched != 1
        or result.text.strip() != str(DAYS[feature])
    ):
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
    parser.add_argument("requirement", nargs="?", help="本轮需要讨论的议题")
    parser.add_argument("--once", action="store_true", help="讨论一轮后退出")
    parser.add_argument("--research", choices=PLANS, help="演示受限检索和撰稿")
    args = parser.parse_args()
    from settings import route

    if args.research:
        await research(route, args.research)
        return
    topic = args.requirement or "为《退潮前》设计一个潮汐防守玩法，只有4人天。"
    await workshop(route, topic, once=args.once)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ModelError as error:
        raise SystemExit(f"推理失败，原因是 {error}") from None
    except asyncio.TimeoutError:
        raise SystemExit("讨论超时") from None
    except KeyboardInterrupt:
        pass

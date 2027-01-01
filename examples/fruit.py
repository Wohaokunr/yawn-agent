"""库存未知时，让居民先查再采。每次运行从同一份初始库存开始。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from yawn_agent import Agent, AgentResult, Model, ToolOutput, tool

if TYPE_CHECKING:
    from yawn_inference import Route

TREES = {1: 3, 2: 7}
HUNGER = 80
NUTRITION = 20


def eat(trees: dict, resident: dict[str, int], tree_id: int | str, amount: int) -> bool:
    """只有结算成功才改变库存。吃饱后重复请求也不会多扣。"""
    hunger = resident["hunger"]
    if tree_id not in trees or not 1 <= amount <= trees[tree_id]:
        return False
    if (amount - 1) * NUTRITION >= hunger:
        return False
    trees[tree_id] -= amount
    resident["hunger"] = max(0, hunger - amount * NUTRITION)
    return True


async def forage(
    model: Model | Route,
) -> tuple[AgentResult, dict[int, int], dict[str, int]]:
    trees = TREES.copy()
    resident = {"hunger": HUNGER}

    @tool(version="1")
    def count_fruit(tree_id: int) -> int:
        """查询指定果树的库存，树不存在时返回 -1。"""
        return trees.get(tree_id, -1)

    @tool(writes=True, version="1")
    def pick_fruit(tree_id: int, amount: int) -> ToolOutput:
        """从指定树采摘并吃掉果实，不接受超出需要的数量。"""
        if not eat(trees, resident, tree_id, amount):
            return ToolOutput("果树不存在、库存不足或数量不合适", status="invalid")
        return ToolOutput(f"吃掉了 {amount} 个果实，饥饿值为 {resident['hunger']}")

    agent = Agent(
        model=model,
        instructions="先查询 1、2 号果树的库存，选一棵够吃的树，一次采够，吃饱即停。",
        tools=[count_fruit, pick_fruit],
    )
    chat = agent.session()
    result = await chat.run(
        f"我的饥饿值是 {HUNGER}，每个果实降低 {NUTRITION}。帮我吃饱。"
    )
    return result, trees, resident


if __name__ == "__main__":
    from settings import route

    answer, stock, person = asyncio.run(forage(route))
    print(answer.text, stock, person, "模型轮数", answer.rounds)
    if person["hunger"] or stock != {1: 3, 2: 3}:
        raise SystemExit("未按要求吃饱，请核对实际库存和写入回执。")
    if not answer.committed:
        raise SystemExit(f"采摘已发生，会话未提交，结束原因为 {answer.reason}。")

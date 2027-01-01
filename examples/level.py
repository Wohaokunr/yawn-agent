"""从仓库根目录运行 python examples/level.py，仅运行一个工期方案。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from yawn_agent import Agent, AgentResult, Model, Structured, Team, tool

if TYPE_CHECKING:
    from yawn_inference import Route


@dataclass
class Asset:
    available: bool


@dataclass
class Plan:
    mode: Literal["定制", "复用", "暂缓"]
    days: int
    choice: str


async def design_level(
    model: Model | Route,
    limit: int,
    *,
    asset="gate_07",
    reuse=3,
    pool=None,
    on_event=None,
):
    # 每个项目独享一份业务证据。模型的口头保证不能代替查询。
    quotes = {}
    verified = tested = False
    choice = "必须在关闸和开炮之间选择"

    @tool
    def find_asset(name: str) -> str:
        """查询内部资源编号。交付时仅说明能否复用。"""
        nonlocal verified
        verified = name == "潮闸" and bool(asset)
        return asset if verified else "未找到"

    @tool
    def estimate(mode: Literal["定制", "复用"]) -> int:
        """根据工时表返回人天，复用报价以资源核验为前提。"""
        if mode == "复用" and not verified:
            return -1
        quotes[mode] = 5 if mode == "定制" else reuse
        return quotes[mode]

    @tool
    def check_power() -> str:
        """核对电池能否同时驱动两台设备。"""
        nonlocal tested
        battery, gate, turret = 6, 4, 5
        tested = max(gate, turret) <= battery < gate + turret
        return choice if tested else "无有效取舍"

    def check(result: AgentResult[Plan]) -> str | None:
        plan = result.require()
        if plan.mode == "暂缓":
            return "暂缓定稿，" + plan.choice
        if not tested or plan.choice != choice:
            return "试玩未证实取舍"
        if plan.mode == "复用" and not verified:
            return "没有核实可复用的潮闸资源"
        if quotes.get(plan.mode) != plan.days or not 0 < plan.days <= limit:
            return "缺少有效报价或超出工期"
        return None

    art = Agent(
        name="美术",
        instructions="查资源库，只回复可否复用。",
        tools=[find_asset],
        output=Structured(Asset, validate=lambda a: a.available == verified),
    )
    dev = Agent(
        name="程序",
        instructions="用工具报价，复用前向美术核实资源。",
        tools=[estimate],
    )
    player = Agent(
        name="试玩",
        instructions="实测供电，原样交付取舍结论。",
        tools=[check_power],
    )
    lead = Agent(
        name="策划",
        instructions="优先定制，兼顾工期和玩家取舍。超期可改用现有资源。"
        "没有可行方案则暂缓，choice 写明阻碍。",
        output=Plan,
    )
    team = Team(
        model=model,
        peers={lead.name: [dev.name, player.name], dev.name: [art.name]},
        members=[lead, dev, player, art],
        leader=lead,
        pool=pool,
    )
    return await team.run(
        f"设计潮闸关卡，开发上限为 {limit} 人天。", check=check, on_event=on_event
    )


async def main():
    from settings import route

    def trace(event):
        if event.kind == "request":
            print(f"  {event.member} → {event.target}  {event.status}")

    result = await design_level(route, 4, on_event=trace)
    print(result.reason, result.text)


if __name__ == "__main__":
    asyncio.run(main())

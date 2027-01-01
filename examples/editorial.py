"""换一个业务。运行 python examples/editorial.py。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from yawn_agent import Agent, Model, Team, tool

if TYPE_CHECKING:
    from yawn_inference import Route


async def edit_notice(model: Model | Route, *, on_event=None):
    hours = "9:00 至 17:00"
    checked = False

    @tool
    def lookup() -> str:
        """查阅本馆最新周末排班。"""
        nonlocal checked
        checked = True
        return hours

    source = Agent(name="资料员", tools=[lookup], instructions="只报告排班事实。")
    writer = Agent(name="作者", instructions="撰稿并根据退稿意见修订。")
    editor = Agent(
        name="编辑",
        instructions="审稿，时间缺失就退修。交付完整通知。",
    )
    team = Team(
        model=model,
        peers={editor.name: [writer.name], writer.name: [source.name]},
        leader=editor,
        members=[editor, writer, source],
    )
    return await team.run(
        "写一条周末开馆通知。",
        on_event=on_event,
        check=lambda r: None if checked and hours in r.text else "尚未核对周末排班",
    )


if __name__ == "__main__":
    from settings import route

    result = asyncio.run(edit_notice(route))
    print(result.reason, result.text)

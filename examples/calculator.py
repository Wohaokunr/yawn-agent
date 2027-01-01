"""请模型调用一次加法工具，再读取它给出的答案。"""

import asyncio

from settings import route

from yawn_agent import Agent, tool


@tool
def add(a: int, b: int) -> int:
    """返回两个整数的和。"""
    return a + b


async def main() -> None:
    agent = Agent(model=route, tools=[add])
    result = await agent.run("请用 add 计算 14 + 28，只返回结果。")
    print(result.text, "实际执行工具次数", result.dispatched)


if __name__ == "__main__":
    asyncio.run(main())

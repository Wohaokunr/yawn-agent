"""库存已可见时，居民只提交行动，由世界在步末核实并结算。"""

import asyncio

from yawn_agent import Agent, Simulation

if __package__:
    from .fruit import HUNGER, NUTRITION, TREES, eat
else:
    from fruit import HUNGER, NUTRITION, TREES, eat


class Orchard:
    def initial(self, names):
        # 使用字符串键，保证 JSON 存档读回后和初始世界完全一致。
        return {
            "trees": {str(k): v for k, v in TREES.items()},
            "people": {name: {"hunger": HUNGER} for name in names},
        }

    def observe(self, state, name):
        return {
            "trees": state["trees"],
            "hunger": state["people"][name]["hunger"],
            "nutrition": NUTRITION,
            "actions": {
                "pick": [
                    f"{tree}/{amount}"
                    for tree, stock in state["trees"].items()
                    for amount in range(1, stock + 1)
                ]
            },
        }

    def advance(self, state, step, actions):
        outcomes = {}
        for name, (_, target) in actions.items():
            tree, amount = target.split("/")
            # 同一步可能有其他居民先采走了果实，必须重查余量。
            ok = eat(state["trees"], state["people"][name], tree, int(amount))
            outcomes[name] = {
                "ok": ok,
                "reason": "picked" if ok else "unavailable",
                "done": True,
            }
        return outcomes


async def main() -> None:
    from settings import route

    resident = Agent(
        name="小林", instructions="一次吃饱，pick 的目标格式是 树号/数量。"
    )
    town = Simulation(model=route, world=Orchard(), agents=[resident], talk=False)
    await town.run(1)
    state = town.state
    print(town.step, state)
    if state["people"]["小林"]["hunger"] or state["trees"] != {"1": 3, "2": 3}:
        raise SystemExit("这一步没有按要求吃饱。")


if __name__ == "__main__":
    asyncio.run(main())

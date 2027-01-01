# 小镇实验 · 32 名居民和一片果林

有负责人和明确交付目标时用 [Team](../api/team.md)。每位参与者只能看到周边，所有行动要在同一时点结算时用 [Simulation](../api/simulation.md)。先体验一个居民的[采摘程序](../../examples/orchard.py)，再扩大到小镇。

## 直接运行

按[安装说明](../releases/migration-rc10.md#从-pypi-安装)安装推理扩展，设置 `OPENAI_API_KEY`。在仓库根目录执行。第一次用一个种子、一个安静的世界、一步，不启用工具。**这会向配置的服务发送私有观察并产生费用**。一轮决策可能需要纠错，单步也可能触发数十次模型调用。

```bash
python -X utf8 examples/town.py --steps 1 --mode silent --seeds 42 --tokens 50000 --calls 64 --tools 0 --out town-results
```

`--tokens` 和 `--steps` 要显式指定正数。`--calls` 和 `--tools` 限制整个世界的推理轮数和工具提议数。`--mode talk` 允许同地交谈，`both` 对每个种子分别跑两个世界，各有一份完整额度。每次模型调用限制 45 秒、最大输出 512 Token。共享 Token 额度会让出站推理顺序结算。已发请求用量缺失时预算账户停止推理。输入可能在响应后才能准确计量，不能保证账单硬上限。

## 观察进度与保存

在仓库根目录保存为 `demo.py`。两个居民在同一次 `run` 中复用连接，历史与观察相互隔离。只需要当前世界时使用 `sim.state`，需要全程记录时才导出 `sim.snapshot()`。

```python
import asyncio

from examples.forest import Forest
from examples.settings import route
from examples.town import RULES
from yawn_agent import Agent, Budget, Simulation


async def main():
    sim = Simulation(
        model=route,
        world=Forest(seed=42),
        seed=42,
        talk=False,
        agents=[Agent(name=name, instructions=RULES) for name in ("小林", "小安")],
        budget=Budget(rounds=4, tokens=8000, max_output_tokens=512),
    )
    await sim.run(1)
    print(sim.step, sim.state["people"])
    trace = sim.snapshot()
    print(trace["frames"][-1]["outcomes"])


asyncio.run(main())
```

## 追踪和续跑

下面两条命令只读可信的本地存档，重做结算并核对统计，不使用凭据或模型。`--event` 可按动作、结果原因或 `mail` 筛选。`incoming` 是本步发送、下一步才看见的话。居民持续原计划时本步 `decision` 和 `observed` 为空。

```bash
python -X utf8 examples/town.py --replay town-results/42-silent-1.json --resident 居民03 --step 1
python -X utf8 examples/town.py --replay town-results/42-silent-1.json --event build
```

续跑先重放，再在**原预算剩余额度**内继续决策，可能收费。保持模型、规则、提示及预算不变，改用新的输出目录。程序内可以从另一个协程调用 `sim.pause()`，等待当前 `run` 返回再保存。`stop()` 会永久停止当前实例。

```bash
python -X utf8 examples/town.py --resume town-results/42-silent-1.json --steps 1 --tokens 50000 --calls 64 --tools 0 --out town-continued
```

## 世界怎么写

只实现三个同步方法。以下环境换成开灯，无需修改框架。住户可选 `switch` 或框架提供的 `wait`。同一回合有多人操作同一个开关，按当步优先顺序依次生效。若世界有稀缺资源，每个动作要检查结算时的剩余数量。

```python
class Room:
    def initial(self, names):
        return {"lit": False}

    def observe(self, state, name):
        return {"lit": state["lit"], "actions": {"switch": ["lamp"]}}

    def advance(self, state, step, actions):
        results = {}
        for name, (verb, target) in actions.items():
            state["lit"] = not state["lit"]
            results[name] = {"ok": True, "reason": "switched", "lit": state["lit"]}
        return results
```

`Forest` 把居民放在七个相连地点。两岸绕行要走四步，累计投入四份木材后下一步起可以直接过河。背包总容量五件，西岸木箱可存十二件。能存取的条件只有位置、库存和容量。采摘取一枚果实，砍树获得一份木材并移除树上剩余果实，补种消耗一枚果实。幼树生长到年龄八，每四步成年树补果，上限三枚。动物每步依种子、时步和个体独立移动并就地觅食。居民每步饥饿值加一，进食降低六，最低为零。初始每人一枚果实，无木材，饥饿值在零至五之间。

当步面对的对象按步初位置确定。语音范围是一处地点。私聊仅投递给明确指定的同地居民，公开说话只给同地其他居民。看见别人行动不等于知道对方库存。赠送实际扣减一枚食物并同步增加收件人库存。收件人背包已满则双方保持原状。消息不触发交易或建设。

## 如何解读研究日志

首个问题是允许同地交谈时，果林和食物分配有什么变化。每个种子只切换 `talk`。两边初始世界、模型、物理规则、行动成本、预算与模型配置一致。两边都可以观察行为、赠送或取放物资。交谈和行动可在同一步发生，不另占时步。收到消息会触发下一次复查，因此实际模型调用量可能不同。环境、准入和争抢独立派生随机序列。外部模型的选择不由种子控制。

| 指标 | 定义 |
| --- | --- |
| `adult_trees`、`trees_by_step` | 期末仍能结果的成年树数，另每 12 步取样。暂时没有果实的成年树仍计入 |
| `hungry_fraction` | 饥饿值至少为 6 的居民时步数，除以居民人数乘已完成步数。每步结算后统计。零步时为 null |
| `food_given` | 成功直接赠送的果实数。木箱存取分别统计，不能仅凭存取判断已经送给别人 |
| `food_eaten` | 按人记录成功进食量，包含零次居民，不包括种植、动物取食和树被砍掉的损失 |
| `speech`、`deliveries` | 分别统计至少送达一人的话语和收件人数。提议、接受和拒绝均为原话自报。履行要另查成功动作、物资变化与对象 |
| `decision_failures`、`action_failures` | 前者记录拒绝、超时、格式和预算等决策失败。后者记录不合法目标、受阻或竞争落败。两者均不计入主动等待 |
| `wakes`、`model_calls`、`attempts` | 已结算唤醒次数、实际推理轮数和传输前记录的尝试数。多轮查询、纠错和被拒绝的准入使这些数可能不同 |
| `tokens`、`reported_tokens`、`unsettled_rounds` | 未知总量为 null，已报告下界单列。取消等造成的已计量未结算推理轮单列 |

`settings` 保留模型名、规则说明、提示版本、参数和预算。`initial` 可核查所有居民的起点。审查某项约定时，先找发起者的 `decisions` 和各收件人的 `mail`，再核对日后对应人物在相应地点的 `outcomes` 和相邻帧库存。保留未履行、改口和反例。没有证据时不判定制度形成。

[本地采样器](../../tests/scenarios/town.py)只供[受控回归](../../tests/test_scenarios.py)使用。它能检验结算与记录能否复现，无法说明在线模型是否会合作。相同种子也不保证真实模型做出相同决定。要重建已有路径，请使用 `--replay`。

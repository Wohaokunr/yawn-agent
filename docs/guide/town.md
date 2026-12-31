# 小镇实验 · 32 名居民和一片果林

[模拟 API](../api/simulation.md) · [树林规则](../../examples/forest.py) · [运行入口](../../examples/town.py) · [独立小世界与验收测试](../../tests/test_simulation.py)

如果工作有负责人和交付目标，使用 [Team](../api/team.md)。如果每个参与者自行决定目标、仅能了解周边，且所有人的行动都要等到同一个时间点结算，使用 `Simulation`。这是本地候选 0.7.0rc8 的新接口，公开的 rc7 尚不包含该接口。

## 直接运行

从本仓库根目录启动 PowerShell。需要 Python 3.10 至 3.x。默认离线模型只做规则采样。核心和林地示例只用标准库。

```powershell
uv venv --python 3.10 .venv-town
$python = '.\.venv-town\Scripts\python.exe'
uv pip install --python $python .
& $python -X utf8 examples/town.py --seeds 42 73 101 --steps 96 --out town-results
```

如果已有本地 wheel，把安装命令中的 `.` 换成本地 wheel 路径，并保留两个示例文件在同一目录。得到六份日志和一份汇总 `town-results/summary.json`。用不同的输出目录保留不同批次，同名结果会被覆盖。

## 最短入口

在仓库根目录保存为 `demo.py`。已有模型时直接替换 `Offline(42)`。可向不同的 `Agent` 分别传入 `model`、`instructions`、`budget` 和只读工具 `tools`。

```python
import asyncio
from yawn_agent import Agent, Simulation
from examples.forest import Forest
from examples.town import Offline

async def main():
    sim = Simulation(
        model=Offline(42), world=Forest(seed=42), seed=42,
        agents=[Agent(name=f"居民{i:02d}") for i in range(32)],
    )
    await sim.run(steps=96)
    print(sim.observe("居民03"))
    print((await sim.run(steps=4))["frames"][-1]["step"])

asyncio.run(main())
```

此例会输出居民 03 的局部视野，再从原世界继续到第 100 步。配对实验使用 `examples/town.py` 里的 `town` 函数，额外向模型说明饥饿、采集、种植和建造的物理规则。

## 追踪和续跑

```powershell
& $python -X utf8 examples/town.py --replay town-results/42-talk-96.json
& $python -X utf8 examples/town.py --replay town-results/42-talk-96.json --resident 居民03 --step 1
& $python -X utf8 examples/town.py --replay town-results/42-talk-96.json --event build
& $python -X utf8 examples/town.py --replay town-results/42-talk-96.json --event mail
& $python -X utf8 examples/town.py --resume town-results/42-talk-96.json --steps 12 --out town-continued
```

`--replay` 按原始意图重做结算并核对统计，不发起模型请求。`--event` 可按动作、结果原因或 `mail` 筛选。`incoming` 表示本步发送、下一步会看见的话。若居民持续原计划，则本步的 `decision` 和 `observed` 为空。`--resume` 先重放再进行新的决策，示例将原世界推进到 108 步。程序内也可在另一个协程中调用 `sim.pause()`，等待当前 `run` 返回，再保存 `sim.snapshot()`。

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

首个问题是允许同地交谈时，果林和食物分配有什么变化。每个种子只切换 `talk`。两边初始世界、模型、物理规则、行动成本、预算与采样规则一致。两边都可以观察行为、赠送或取放物资。交谈和行动可在同一步发生，不另占时步。收到消息会触发下一次复查，因此实际模型调用量可能不同。环境、行动、语言、准入和争抢分别使用独立随机序列。

| 指标 | 定义 |
| --- | --- |
| `adult_trees`、`trees_by_step` | 期末仍能结果的成年树数，另每 12 步取样。暂时没有果实的成年树仍计入 |
| `hungry_fraction` | 饥饿值至少为 6 的居民时步数，除以居民人数乘已完成步数。每步结算后统计。零步时为 null |
| `food_given` | 成功直接赠送的果实数。木箱存取分别统计，不能仅凭存取判断已经送给别人 |
| `food_eaten` | 按人记录成功进食量，包含零次居民，不包括种植、动物取食和树被砍掉的损失 |
| `speech`、`deliveries` | 分别统计至少送达一人的话语和收件人数。提议、接受和拒绝均为原话自报。履行要另查成功动作、物资变化与对象 |
| `decision_failures`、`action_failures` | 前者记录拒绝、超时、格式和预算等决策失败。后者记录不合法目标、受阻或竞争落败。两者均不计入主动等待 |
| `wakes`、`model_calls`、`attempts` | 已结算唤醒次数、实际推理轮数和提供方报告的尝试数。多轮查询、纠错和被拒绝的准入使这些数可能不同 |
| `tokens`、`reported_tokens`、`unsettled_rounds` | 未知总量为 null，已报告下界单列。取消等造成的已计量未结算推理轮单列。离线模型没有计费 token |

`settings` 保留模型名、规则说明、提示版本、参数和预算。`initial` 可核查所有居民的起点。审查某项约定时，先找发起者的 `decisions` 和各收件人的 `mail`，再核对日后对应人物在相应地点的 `outcomes` 和相邻帧库存。保留未履行、改口和反例。没有证据时不判定制度形成。

离线采样器从局部可选动作中抽取，饥饿时提高进食、取物和采摘的权重，另用独立序列选择是否说出当下计划。它不会理解话语或预定参与者的职业和故事。对照差异可由唤醒时机引起。这些数据只检验实验管线，不能回答真实模型是否会合作。

## 显式启用真实模型

另行安装 `yawn-agent-inference 0.7.0rc4`、`yawn-inference 0.1.15` 和它们的依赖。准备环境变量 `YAWN_TOWN_KEY`，以下命令才会访问外部模型，可能产生费用。请仅使用可交给该服务的合成世界。

```powershell
& $python -X utf8 examples/town.py --online MODEL_ID --tokens 50000 --calls 64 --tools 0 --steps 2 --seeds 42 --out town-online
```

上限对每个世界分别生效，一个种子创建两个世界。模型请求限制为 45 秒，单次最多输出 512 tokens。总量依据服务实际报告，输入消耗可能在响应后才得知，不能保证精确的费用硬上限。未报告用量时有限额度账户不能继续推理。相同种子不能保证在线选择一致。复现已有路径使用 `--replay`。

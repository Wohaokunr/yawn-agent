# 用 YawnAgent 做一个会解决问题的助手

需要 Python 3.10 及以上。执行 `python -m pip install "yawn-agent[inference]==0.7.0rc10"`。升级已有项目请先看[迁移指南](../releases/migration-rc10.md)。先在运行进程的环境中设置 `OPENAI_API_KEY`，密钥不要写进代码、版本库或日志。

下面的代码块可以分别复制到仓库根目录的 `demo.py`，用 `python demo.py` 运行。它们从 [examples/settings.py](../../examples/settings.py) 读取同一份在线配置。若要在空目录里起步，直接复制[首页完整程序](../../README.md)。模型请求可能计费，工具、修复、协作和模拟都可能触发多轮推理。

## 1 第一个 Agent

把任务交给 `Agent`，等待它返回结果。`text` 是最后的文字，`reason` 解释为什么结束。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent

agent = Agent(model=route, instructions="你是一个友善的助手。")
result = asyncio.run(agent.run("你好"))
print(result.reason, result.text)
```

在已经运行事件循环的环境里，直接用 `await agent.run("你好")`。每次独立调用都从空历史开始。

## 2 模型配置

`Route` 记录模型、服务地址、凭据和协议。示例使用 `gpt-6-luna`、`https://api.openai.com/v1` 和 `api="responses"`，需要账号有该模型的访问权限。协议由服务端支持的接口决定。切换模型时，只改共享配置，不动各个任务。创建定义和会话不会访问网络。

只翻译一句话，无需工具或对话历史时，可以直接调用推理库。

```python
import asyncio

from examples.settings import route
from yawn_inference import complete

answer = asyncio.run(complete(route, "翻译成英文：图书馆本周六上午九点开门。"))
print(answer.text)
```

## 3 添加工具

模型看不到本地库存。给一个普通函数加 `@tool`，框架从函数名、文档字符串和类型注解生成定义，校验参数后才执行函数。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, tool

trees = {1: 3, 2: 7}


@tool
def count_fruit(tree_id: int) -> int:
    """查询指定果树的库存，不存在时返回 -1。"""
    return trees.get(tree_id, -1)


agent = Agent(model=route, tools=[count_fruit])
result = asyncio.run(agent.run("请用 count_fruit 查第二棵树还有多少果实。"))
print(result.text, "实际调用", result.dispatched)
```

模型可以选择不用工具。需要凭据时请核对实际调用和业务数据。彼此独立的只读工具可以显式声明 `parallel_safe=True`。同步阻塞 I/O 用 `thread_limit=2` 等正数限制后台线程，简单的字典查询无需开线程。

## 4 多轮对话

一个 `session` 保存一个会话的已提交记录。在不同用户之间共享 Agent 定义时，分别创建会话。两轮之间不会保留框架自建的网络连接。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent


async def main():
    chat = Agent(model=route).session()
    await chat.run("我叫小明。")
    result = await chat.run("我叫什么名字？")
    print(result.text)


asyncio.run(main())
```

同一个会话一次只处理一个任务。不同会话可并发运行，批量收集时可用 [SessionGroup](../api/team.md#sessiongroup)。

## 5 动态上下文

每次准备请求时读取当下可见的业务数据。`context` 提供本轮信息，避免把不断变化的库存当成长期记忆。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, AgentRound, Message

stock = {1: 3, 2: 7}


async def inventory(step: AgentRound) -> tuple[Message, ...]:
    return (Message("user", f"本轮可见的库存为 {stock}"),)


agent = Agent(model=route, context=inventory)
chat = agent.session(history_chars=8000)
answer = asyncio.run(chat.run("哪棵树上的果实更多？"))
print(answer.text)
```

`chat.run(..., context=[...])` 只追加这次任务所需的数据。上下文本身不写入会话，模型仍可能在回答里引用其中的内容。`ContextWindow` 限制实际送进模型的信息，`history_chars` 限制会话保留量，检查点另存恢复证据。三者用途见[上下文与存储](../api/context.md)。

## 6 写入工具

采摘会改变世界。用 `writes=True` 标出副作用，保留会话来核对回执。下面的例子只操作内存里的字典。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, ToolOutput, tool

trees = {1: 3, 2: 7}
resident = {"hunger": 80}


@tool(writes=True, version="1")
def pick_fruit(tree_id: int, amount: int) -> ToolOutput:
    """采摘并立即吃掉果实，每个降低 20 点饥饿值。"""
    if tree_id not in trees or not 1 <= amount <= trees[tree_id]:
        return ToolOutput("果树或数量无效", status="invalid")
    if (amount - 1) * 20 >= resident["hunger"]:
        return ToolOutput("超出需要", status="invalid")
    trees[tree_id] -= amount
    resident["hunger"] = max(0, resident["hunger"] - amount * 20)
    return ToolOutput(f"饥饿值为 {resident['hunger']}")


chat = Agent(model=route, tools=[pick_fruit]).session()
result = asyncio.run(chat.run("请从 2 号树采 4 个果实吃掉。"))
print(result.reason, result.committed, trees, resident)
```

以实际库存和饥饿值判断是否吃饱。示例正确结算一次后，2 号树剩 3 个，饥饿值为 0。运行 [fruit.py](../../examples/fruit.py) 可以让居民先自行查询，再选择果树。

临时任务可以不写版本。若要跨进程恢复，第一次保存前就给相关工具声明稳定的 `version`，业务语义改变时升级版本。旧的临时注册不能靠事后补一个版本号找回身份。

## 7 结构化输出

程序需要两个整数时，可以直接指定 dataclass。框架校验输出，并在允许的修复次数和预算内尝试纠正格式。

```python
import asyncio
from dataclasses import dataclass

from examples.settings import route
from yawn_agent import Agent


@dataclass
class Action:
    tree_id: int
    amount: int


agent = Agent(model=route, output=Action)
result = asyncio.run(agent.run("饥饿值 80，每个果实降低 20。树 1 有 3 个，树 2 有 7 个。选一棵一次采够。"))
action = result.require()
print(action.tree_id, action.amount)
```

`require()` 只返回已通过校验的结果，否则抛出 `ModelError`。类型正确仍需要核实实际库存。用 `Structured(Action, validate=..., repairs=...)` 可加入业务约束，详见[结构化校验](../api/model.md#structured)。

## 8 流式输出

提供异步 `on_text` 就会启用文本流。每个片段都等显示函数返回后才继续读取。以下是两个有独立最终结果的连续任务。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent


async def display(text: str) -> None:
    print(text, end="", flush=True)


async def main():
    chat = Agent(model=route).session()
    first = await chat.run("用两句话讲一个果园里的故事。", on_text=display)
    if first.committed:
        second = await chat.run("再加一句结尾。", on_text=display)
        print("\n", second.reason, second.committed)


asyncio.run(main())
```

一次性任务同样支持 `await agent.run(message, on_text=display)`。片段仅供预览，流中断、授权撤回或回调出错都可能使任务无法提交。已发布内容不会被自动重试重放。结构化任务和 `dry_run` 关闭文本预览。要观察工具与控制事件，用 [AgentRun.stream](../api/core.md#agentrunstream)；提前离开上下文会中止并等待生产任务清理。

## 9 工具分组

将不常用的工具放进组，减少每次请求携带的定义。查目录只返回可发现的元数据，激活才改变下一轮发给模型的工具。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, tool


@tool(group="果园")
def stock() -> int:
    """读取果园今日可采总量。"""
    return 10


chat = Agent(model=route, tools=[stock]).session(allowed_tools=frozenset({"stock"}))
run = chat.turn()
print([item.name for item in run.discover("果园")])
run.activate("果园")
result = asyncio.run(run.run("查询今日果园可采总量。"))
print(result.text)
```

`active_groups` 可以设置会话初始组。`allowed_tools` 是权限上限，`activate` 不能扩大它。模型提出调用后还要再核对可用性、`current` 和 `permit`。需要按名称找工具时可用 `run.discover(query="库存", limit=5)`。

## 10 预算与限制

`Budget` 同时约束任务总轮数、工具次数和单次输出。传输失败时，逻辑轮次与真正发出的尝试数可能不同。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, Budget

agent = Agent(model=route, budget=Budget(rounds=2, tool_calls=1, max_output_tokens=512))
result = asyncio.run(agent.run("用一句话解释为什么果树需要授粉。"))
print(result.reason, result.rounds, result.attempts)
print(result.proposals, result.dispatched, result.reused)
print(result.input_tokens, result.output_tokens, result.tokens, result.reported_tokens)
```

`tokens=None` 表示总量未知，`reported_tokens` 是已知下界。需要限制总量时，配合可信的 `estimate_input` 为每次输入预留空间。剩余 100、预留 30、单次上限 80 时，最多允许输出 70。低估输入仍可能超支。共享 Token 上限会串行计量模型请求，未设该上限时各成员可以并发推理。

## 11 多智能体协作

写作和审稿需要不同的职责。由负责人决定何时委派，成员只接收发给自己的任务。成员单独配置的模型优先于团队默认值。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, Team

writer = Agent(name="writer", instructions="先撰写，再向 reviewer 索取意见后定稿。")
reviewer = Agent(name="reviewer", instructions="指出一处含糊的表述，建议具体改法。")
team = Team(model=route, members=[writer, reviewer], leader=writer)
result = asyncio.run(team.run("写一段给新生看的人工智能介绍。"))
print(result.reason, result.text)
```

`Team.run` 的嵌套委派共用本次任务的连接和团队预算。保留 `team.session()` 可以继续讨论。想由程序决定谁先发言，可以看[策划会](../../examples/roundtable.py)。[编辑部](../../examples/editorial.py)和[关卡设计](../../examples/level.py)展示如何用真实工具结果验收提案。

## 12 Simulation

当世界已掌握可见库存时，直接提供观察，让居民提交行动。世界按同一时步收齐意图，再依次核实资源是否还够。这能省去查库存和汇报结果的额外推理。

```python
import asyncio

from examples.orchard import Orchard
from examples.settings import route
from yawn_agent import Agent, Simulation

resident = Agent(name="小林", instructions="一次吃饱。pick 的目标格式为 树号/数量。")
town = Simulation(model=route, world=Orchard(), agents=[resident], talk=False)
asyncio.run(town.run(1))
print(town.step, town.state)
record = town.snapshot()
print(record["frames"][-1]["outcomes"])
```

`run(n)` 只推进，返回 `None`。`state` 读出隔离的当前状态。`snapshot()` 才复制完整记录，含居民私有观察。持续动作未完成的居民可以跳过决策。多人争抢、暂停和可信回放见[森林实验](town.md)。

## 13 暂停与恢复

`turn()` 让一个任务可以被单独寻址。下面在任务开始时发出一次暂停请求，再从同一个会话继续。实际应用可以让已验证身份的控制端在任务运行中调用 `steer`。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent


async def main():
    def observe(event):
        if event.kind == "start":
            run.steer(kind="pause")

    chat = Agent(model=route).session(on_event=observe)
    run = chat.turn()
    paused = await run.run("给果园的公告拟一个标题。")
    if paused.reason == "paused":
        result = await chat.resume()
        print(result.text)


asyncio.run(main())
```

暂停会释放本次自建连接，恢复时按需重建。跨进程要同时保存有 `scope` 的会话快照、待办检查点和可能存在的共享账本。不要把网络对象或密钥写进记录。详见[持久化与单次领取](advanced.md#保存与领取)。

## 14 审批和写入对账

审批前先展示实际待执行的操作。示例只预订一张内存中的座位，输入 `y` 才同意。异步服务应把审批交给自己的交互界面。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, Wait, tool

seats = set()


@tool(version="1", confirm=lambda _: Wait("confirm", "预订 A1 座位？", "A1-v1"))
def reserve() -> str:
    """预订 A1 座位。"""
    seats.add("A1")
    return "已预订"


async def main():
    chat = Agent(model=route, tools=[reserve]).session()
    result = await chat.run("请调用 reserve 预订 A1 座位。")
    if result.waiting:
        answers = {item.id: input(item.wait.prompt).strip() == "y" for item in result.waiting}
        result = await chat.resume(answers)
    print(result.reason, seats)


asyncio.run(main())
```

`confirm` 隐含写入。模型的 `ToolCall.id` 用于配对消息，`Pending.id` 用于答复审批，`ToolContext.operation_id` 用于目标系统去重和对账。若 `chat.uncertain` 有值，先按它的 `id` 查询目标端。证实成功才调用 `chat.reconcile(receipt.id, outcome="success")`。证实未执行用 `"not_executed"`，无法证明则保留 `"unknown"`，暂不重发。框架不能替任意外部系统保证恰好一次执行。

## 15 自定义模型

已有模型服务时，只需让实例实现 `async def complete(self, request: ModelRequest) -> Reply`。从 `yawn_agent` 导入这三个类型即可使用核心包，生命周期由实现方管理。下面的应用规则限制数据可以离开设备的范围。它仍调用真实的上游模型。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent, Model, ModelError, ModelRequest, Reply
from yawn_agent.integrations.inference import InferenceModel
from yawn_inference import Client


class TextOnly:
    def __init__(self, upstream: Model):
        self.upstream = upstream

    async def complete(self, request: ModelRequest) -> Reply:
        if any(message.media for message in request.messages):
            raise ModelError("media_blocked", attempts=0, tokens=0)
        return await self.upstream.complete(request)


async def main():
    async with Client({"default": route}) as client:
        model = TextOnly(InferenceModel(client))
        result = await Agent(model=model).run("写一句欢迎语。")
        print(result.text)


asyncio.run(main())
```

自定义模型负责提供准确的用量、重查可撤销的权限并关闭自己打开的流。透传 `ModelRequest` 时保留 `current`、`on_text`、预算和工具目录。只需使用官方模型时，直接传 `route` 即可。

## 16 长期运行的服务

机器人或服务器可以让多个独立任务共用应用生命周期中的连接。以下两个用户各自从空历史开始，共享一个宿主拥有的客户端。

```python
import asyncio

from examples.settings import route
from yawn_agent import Agent
from yawn_agent.integrations.inference import InferenceModel
from yawn_inference import Client


async def main():
    async with Client({"default": route}) as client:
        agent = Agent(model=InferenceModel(client))
        first, second = await asyncio.gather(agent.run("你好"), agent.run("早上好"))
        print(first.text, second.text)


asyncio.run(main())
```

在实际服务中，在启动时进入客户端上下文，停服时先停止接单、等待在途请求结束，再退出。单次借用的 `Endpoint` 带可变诊断，不能交给并发用户共用。

## 17 内部架构与高级扩展

标准任务从定义创建一次执行，依次准备上下文、申领预算、调用模型、校验工具并提交。应用自有消息协议可接入 `RunPlan`。需要大文件引证、审核或目标端对账时，按[服务接入说明](advanced.md)选择扩展点。

- [公开接口分层](../api/surface.md)列出保留和迁移的符号。
- [执行顺序与所有权](../architecture/lifecycle.md)说明取消、审批和计时。
- [推理集成](../api/inference.md)说明请求转换、错误和计量。
- [性能对照](../performance/routes-rc10.md)说明哪些数据来自受控实验。

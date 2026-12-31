# YawnAgent 中文使用指南

[项目文档](../README.md) · [系统架构](../architecture/overview.md) · [API 参考](../api/README.md)

本文对应本地候选 `0.7.0rc9`。从 rc7 或 rc8 升级先看[接口迁移](../releases/0.7.0rc9/migration.md)。支持 Python 3.10 及以上的 Python 3 版本。核心包只依赖 Python 标准库。模型由应用提供，可以先用几行 Python 模拟模型，等工具和业务流程跑通后再接入推理服务。

**第一次用**，从[安装](#安装)和[第一次对话](#第一次对话)开始。独立的多份输入看[独立并发](#独立并发)，已有会话需要接纳决定看[多成员协作](#多成员协作)，负责人自主委派看[第一支团队](#第一支团队)。只有[接入模型服务](#接入模型服务)会访问配置的服务，其余示例都能离线运行。

| 我想做什么 | 从哪里开始 |
| --- | --- |
| 同一份定义同时服务多个用户 | [第一次对话](#第一次对话) · [独立并发](#独立并发) |
| 把目标交给成员，自主分工、退修并复核 | [第一支团队](#第一支团队) · [从旧代码迁移](../releases/0.7.0rc9/migration.md) |
| 让助手记住上次对话，临时附上资料 | [管理会话和上下文](#管理会话和上下文) |
| 让模型查库存，限制能查的商品 | [让模型调用工具](#让模型调用工具) |
| 取得可以直接交给 Python 使用的对象 | [结构化回答和自动纠错](#结构化回答和自动纠错) |
| 控制费用、请求次数和等待时间 | [设置预算](#设置预算) |
| 边生成边展示，接受用户更正或暂停 | [流式输出](#流式输出)和[运行中纠偏](#运行中纠偏) |
| 批准写操作，处理写完后断线 | [审批和写入对账](#审批和写入对账) |
| 重启后接着运行 | [保存和恢复](#保存和恢复) |
| 分配私有资料，收集多份意见 | [多成员协作](#多成员协作) |
| 沿用已有消息格式和工具协议 | [接入已有应用](#接入已有应用) |
| 判断任务能不能重试 | [排查未完成的任务](#排查未完成的任务) |

要运行没有负责人和共同目标的持续世界，请使用[小镇实验](town.md)所需的本地候选版。

## 安装

从当前源码仓库根目录打开 PowerShell，用 `uv` 创建独立环境。下面的命令只安装核心库。示例默认离线，构建工具未缓存时安装过程可能需要联网。

```powershell
uv venv --python 3.10 .venv-guide
$python = '.\.venv-guide\Scripts\python.exe'
uv pip install --python $python .
& $python -I -c "import yawn_agent as y; print(y.__file__, y.Agent.run)"
```

## 第一次对话

把下面的代码保存为 `demo.py`，执行 `& $python -I -X utf8 .\demo.py`。

```python
import asyncio
from yawn_agent import Agent, ModelRequest, Reply

class Echo:
    async def complete(self, request: ModelRequest) -> Reply:
        return Reply("收到：" + request.messages[-1].text)

async def main():
    agent = Agent(Echo())
    answer = await agent.run("你好")
    print(answer.text)
    print(answer.reason, answer.committed, answer.rounds)

asyncio.run(main())
```

```text
收到：你好
stop True 1
```

`Echo.complete` 收到一组消息，返回一条 `Reply`。这里的“收到”由示例自己拼接，换成真正的模型后，调用会话的方式相同。脚本用 `asyncio.run` 启动事件循环。在已有异步应用中直接 `await agent.run(...)` 即可。

| 对象 | 生命周期 | 什么时候需要它 |
| --- | --- | --- |
| `Agent` | 一份可复用的定义 | 配置模型、指令、工具和默认预算 |
| `AgentSession` | 同一身份、同一可见范围内的一段对话 | 连续追问、保留历史、处理待审批任务 |
| `AgentRun` | 一次执行，用完即结束 | 需要流式输出、纠偏或异常现场时，先取 `run = chat.turn()` |
| `AgentResult` | 一次执行的结果 | 看正文、校验后的值、结束原因、提交情况和累计消耗 |

一次独立问答用 `await agent.run(text)`。追问、审批或写入先保留 `chat = agent.session()`，每轮用 `await chat.run(text)`。结构化约束可只传给一轮，例如 `await chat.run(text, output=Order)`。需要持有执行对象时，改用 `run = chat.turn()` 和 `await run.run(text)`。同一会话一次只能执行一个任务。并发服务多个用户时，为各自的身份和可见范围创建独立会话。

## 独立并发

独立输入需要限流并按输入顺序返回时，用 `WorkerPool.map`。每个键对应一次 `work(value)`，键也用于该池的并发限制。下面复用同一个定义，两次执行各有自己的临时历史。

```python
import asyncio
from yawn_agent import Agent, Reply, WorkerPool

class Echo:
    async def complete(self, request):
        return Reply(request.messages[-1].text)

async def main():
    agent = Agent(Echo())
    pool = WorkerPool(lambda: (2, 1))
    replies = await pool.map(agent.run, {"甲": "苹果", "乙": "梨"})
    assert [(k, r.text) for k, r in replies.items()] == [("甲", "苹果"), ("乙", "梨")]

asyncio.run(main())
```

若任务抛出异常，`map` 会清理其余工作后向上抛出。正常返回的 `AgentResult` 即使未完成也是一个值。需要保存追问、审批或写入记录时，每个用户应保留自己的 `chat = agent.session(scope=...)`。若要独立保留各席位的失败、接纳或撤回某份决定，用 [SessionGroup](#多成员协作)。

## 第一支团队

把下面的代码保存为仓库根目录的 `demo.py`，执行 `& $python -X utf8 demo.py`。离线模型来自[独立示例文件](../../examples/offline_team.py)，只给出模型回复和工具提案。这里让编辑验收一条通知，作者可以直接向资料员求证。

```python
import asyncio
from yawn_agent import Agent, Team, tool
from examples.offline_team import EditorialModel

@tool
def lookup() -> str:
    """查询本馆周末排班。"""
    return "9:00 至 17:00"

source = Agent(name="资料员", instructions="只报告排班事实。", tools=[lookup])
writer = Agent(name="作者", instructions="撰稿并根据退稿意见修订。")
editor = Agent(name="编辑", instructions="审稿，时间缺失就退修。")
team = Team(
    [editor, writer, source], leader=editor, model=EditorialModel(),
    peers={editor.name: [writer.name], writer.name: [source.name]},
)

def trace(event):
    if event.kind == "request":
        print(event.member, "→", event.target, event.status)

result = asyncio.run(team.run("写一条周末开馆通知。", on_event=trace))
print(result.reason, result.text)
```

```text
编辑 → 作者 new
编辑 → 作者 follow_up
作者 → 资料员 new
stop 周末开放时间为9:00 至 17:00。
```

`Team(..., peers=...)`按发起者列出可以主动联系的人。上例中编辑能找作者，作者能找资料员，资料员没有出边。省略整份映射时每人可联系同队其他人。显式提供映射时缺少的行等同于空列表。`allowed_tools` 对成员的工具也使用这一规则。两份授权相互独立。可用 `description` 公开说明能力，私有指令留在 `instructions`。模型根据工具目录决定何时向谁提问。离线模型的决策是预设的，换成自己的 `Model` 即可尝试其他任务。给个别成员指定 `model=` 可以覆盖默认模型。

每次 `team.run` 从空白会话开始。连续追问同一项目时保留 `thread = team.session()`，再调用 `await thread.run(...)`。写工具也使用显式会话，方便审批和对账。只要答复时读 `result.text`，正式交付前检查 `result.completed` 和 `result.committed`。可选 `check` 接收负责人候选结果，返回 `None` 通过，返回非空原因则得到 `blocked`。出现执行错误时查看 `reason` 和 [事件](../api/team.md#teamsessionrun)。普通模型回复不能证明业务条件已满足。

```powershell
& $python -X utf8 examples/editorial.py
& $python -X utf8 examples/level.py
```

[通知示例](../../examples/editorial.py)要求真实查询排班后才能验收。[潮闸示例](../../examples/level.py)让程序和试玩并行评估，工期缩短后程序自行向美术核验资源。尝试把 `asset` 设为空字符串，或调整 `reuse`。最终结果会核对实际报价、试玩结论和工期。使用 `Structured` 限制美术只能交付布尔结论，资源编号保留在美术会话中。

## 接入模型服务

这一步可选。下面的命令假定同级目录有 `yawn-inference` 的 0.1.15 源码。也可以将两个路径分别换成 [yawn-inference 0.1.15](https://github.com/Wohaokunr/yawn-inference/releases/tag/v0.1.15) 与 [yawn-agent-inference 0.7.0rc4](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7) 的 wheel 路径。

```powershell
uv pip install --python $python ../yawn-inference ./integrations/yawn-agent-inference
```

从应用配置或密钥服务提供三个环境变量。`YAWN_DEMO_MODEL` 是模型名，`YAWN_DEMO_URL` 是兼容服务的 API 基础地址，例如 `https://example.invalid/v1` 这样的格式，`YAWN_DEMO_KEY` 是访问密钥。不要把密钥写进源码、消息、工具参数或日志。

**下面的脚本会向你指定的服务发送内容，可能产生费用。** 默认使用 Chat Completions 协议。服务要求 Responses 协议时，在 `openai_model` 中显式传 `api="responses"`。

```python
import asyncio
import os
from yawn_agent import Agent, Budget
from yawn_agent_inference import openai_model

async def main():
    async with openai_model(
        os.environ["YAWN_DEMO_MODEL"],
        base_url=os.environ["YAWN_DEMO_URL"],
        api_key=os.environ["YAWN_DEMO_KEY"],
    ) as model:
        agent = Agent(model, instructions="用简短中文回答。")
        chat = agent.session()
        result = await chat.run(
            "一句话解释什么是协程。",
            budget=Budget(rounds=1, model_seconds=30, max_output_tokens=256),
        )
        print(result.text if result.committed else result.reason)

asyncio.run(main())
```

团队接入时，在同一个上下文内将[第一支团队](#第一支团队)里的 `EditorialModel()` 换成 `model`，在 `async main()` 内用 `await team.run(...)`。外部传入的模型由其创建者负责关闭。长期运行的应用可以在启动时创建客户端，在应用关闭时退出上下文。复用客户端和 Agent，每段对话单独创建会话。客户端必须在所有使用它的任务结束后再关闭。

已有自己的模型客户端时，只需实现第一节的 `complete` 接口。按照 `request.messages` 的顺序发送消息，使用本次 `request.tools`，遵守输出上限。排队后和每次重试前重新检查可选的 `await request.current()`，失去授权就停止发送。通过 `Reply` 或 `ModelError` 上报本次调用中所有尝试的实际用量。未获得的计数保留 `None`。完整的翻译示例见[推理适配器](../../integrations/yawn-agent-inference/README.md)。

## 管理会话和上下文

同一个 `chat` 连续调用两次，第二次就能读到第一次的历史。下面的离线模型按角色寻找用户消息，同时检查一次性附带的资料有没有被带到下一轮。

```python
import asyncio
from yawn_agent import Agent, ContextWindow, Message, Reply

class Notebook:
    async def complete(self, request):
        questions = [m.text for m in request.messages if m.role == "user"]
        if len(questions) == 1:
            assert any(m.text == "库存今天更新" for m in request.messages)
            return Reply("记下了")
        assert all(m.text != "库存今天更新" for m in request.messages)
        return Reply("你上次说：" + questions[0])

async def main():
    agent = Agent(Notebook(), instructions="只回答库存问题。",
                  window=ContextWindow(chars=4000, tool_chars=800))
    chat = agent.session(scope="demo:shop:7", history_chars=12000)
    await chat.run("我想买蓝色笔", context=(Message("developer", "库存今天更新"),))
    print((await chat.run("我想买什么？")).text)
    print([m.role for m in chat.messages])

asyncio.run(main())
```

第二轮输出 `你上次说：我想买蓝色笔`。历史中只有两组 `user` 和 `assistant` 消息。请按资料的用途选择放置位置。

- **长期规则**放在 `instructions`。需要每次请求都刷新时，可以给 `Agent(context=...)` 传异步函数，接收 `AgentRound`，返回消息元组。
- **本次任务资料**放在 `chat.run(..., context=...)`。框架在本次执行的每次模型请求末尾附加它，恢复时需要重新提供。资料本身不写入历史和检查点，模型仍可能在回答或工具参数里复述。仅将可信规则设为 `developer` 消息。
- **长期历史**由会话提交。`ContextWindow` 控制本次送给模型的字符量，`history_chars` 控制会话长期保留量，默认不限制留存。历史按完整轮次淘汰，过大的单轮可能整轮不保留。工具参数和媒体引用也占空间。大结果先用 `Agent(project=...)` 提取必要字段，或只返回受权限保护的引用。
- **访问授权**由你的应用负责。`scope` 标识会话归属。线上应用还要绑定异步的 `current() -> bool` 复核当前访问权。避免运行中直接修改 `chat.messages`。

## 让模型调用工具

模型先提出工具名和 JSON 参数。框架校验并调用本地函数，把结果按调用 ID 回填，随后模型生成最终回答。下面用一个固定提案演示整个过程。

```python
import asyncio
from yawn_agent import Agent, Budget, Reply, ToolCall, tool

@tool
def stock(sku: str) -> int:
    """按商品编号查询可用库存。"""
    return {"blue": 12, "black": 5}[sku]

class Clerk:
    async def complete(self, request):
        last = request.messages[-1]
        if last.role == "tool":
            return Reply(f"蓝色笔还有 {last.text} 支。", tokens=3)
        call = ToolCall("query-1", "stock", '{"sku":"blue"}')
        return Reply(tool_calls=(call,), tokens=4)

async def main():
    catalog = stock.restrict(sku=["blue"])
    agent = Agent(Clerk(), tools=[catalog], budget=Budget(rounds=2, tokens=7))
    chat = agent.session(allowed_tools=frozenset({"stock"}))
    result = await chat.run("蓝色笔还有多少？")
    print(result.text)
    print(result.rounds, result.dispatched, result.tokens)

asyncio.run(main())
```

输出 `蓝色笔还有 12 支。` 和 `2 1 7`。两次模型推理、一次工具派发、共 7 个模拟 token。换成真实模型时，由适配器生成 `ToolCall`，业务代码保留工具和会话即可。

**给工具划定范围**

1. 用带类型标注和说明的函数声明工具。`@tool` 适合默认配置。需要选项时先定义普通函数，再调用 `tool(fn, writes=True)` 等。凭据和数据库连接由应用绑定，模型只提供业务参数。
2. `restrict` 同时缩小模型看到的参数枚举和实际校验范围。`allowed_tools` 限制工具名称。单次 `chat.run(..., allowed_tools=frozenset())` 可禁用全部工具。可选工具组通过 `tool(fn, group="files")` 声明，在执行前调用 `run.activate("files")`。
3. 给 `agent.session(permit=...)` 传异步函数，接收 `ToolCall`，按当前身份和目标复核。权限检查可能重复发生，应当没有副作用。真正修改资源时，目标服务仍要检查权限和版本。
4. 同步函数默认占用事件循环。阻塞式 I/O 可用 `tool(fn, thread_limit=4)` 并在底层设置超时。只有彼此独立、只读且不会提前终止任务的函数才适合 `parallel_safe=True`。

想先预览模型的工具提案时，创建 `run = chat.turn()`，设置 `run.dry_run = True` 后执行 `await run.run(text)`。查看结果的 `planned` 和 `checks`。预览仍会发起真实推理，跳过工具派发、动态工具授权和审批，也不会提交历史。正式执行时必须重新核验。

需要配置工具时，可以直接用 `@tool(writes=True, version="archive-1")`。装饰后的名称是 `Tool`。如果业务代码还要调用原函数，使用 `archive_tool = tool(archive, writes=True, version="archive-1")`。两种写法使用同一套校验和派发逻辑。变更绑定资源时同步更换版本或可信审批引用。

## 结构化回答和自动纠错

只关心字段和类型时，把可信的 dataclass 传给 `output` 即可。需要校验“数量不能超过本次库存”时，用 `Structured` 把本次查到的库存和校验规则绑定起来。

```python
import asyncio
from dataclasses import dataclass
from yawn_agent import Agent, Budget, Reply, Structured

@dataclass
class Order:
    quantity: int

class Planner:
    async def complete(self, request):
        corrected = "请减少数量" in request.messages[-1].text
        return Reply('{"quantity":2}' if corrected else '{"quantity":9}', tokens=2)

async def main():
    available = 3
    order = Structured(
        Order,
        validate=lambda x: 1 <= x.quantity <= available or "stock",
        rules={"stock": ("$.quantity", "请减少数量，选择 1 到 3。")},
        repairs=1,
    )
    chat = Agent(Planner()).session()
    result = await chat.run("安排一笔订单", output=order, budget=Budget(rounds=2))
    if result.reason == "stop":
        print(result.require().quantity, result.rounds)
    else:
        print(result.reason)

asyncio.run(main())
```

第一次回复符合类型，但 9 超过了库存。框架只回传预先定义的纠错提示，第二次返回 2，脚本输出 `2 2`。`require()` 成功时取得 `Order`，否则抛出 `ModelError`。想自行处理缺失值时可以读 `result.value`。

`repairs=1` 允许一次纠错，纠错期间关闭工具，继续使用原任务预算。不要在提示里拼接数据库异常、原始敏感值或内部权限信息。通过结构校验后，真正下单前还需重新核对库存。

## 设置预算

`Agent(budget=...)` 设默认上限，`chat.run(..., budget=...)` 进一步收紧当前任务。`Budget` 默认有 8 轮，单独指定其他字段时也会带上这个默认值。只需要修改一项时可用 `dataclasses.replace(agent.budget, tokens=500)`，其他上限保持原值。若要让多个任务共用总额，给各个会话绑定同一个 `SharedBudget`。

| 字段 | 如何理解 |
| --- | --- |
| `rounds` | 模型推理轮数。普通 Agent 最后一轮留给最终回答，想调用一次工具再总结至少留两轮 |
| `tool_calls` 和 `batch` | 限制工具调用总量以及单批提案数、参数大小、并行度 |
| `tokens` | 本任务累计用量，包含供应商报告的输入和输出。恢复沿用已消费额度 |
| `max_output_tokens` | 单次请求的输出上限，不能限制输入的实际计费 |
| `seconds` 和 `model_seconds` | 前者限制任务活跃时间，后者限制单次模型请求。等待用户审批的空闲时间不计入活跃时间 |

库存示例里，最后一次回答刚好用完 7 个 token，仍能提交。把上限改成 4，第一轮就花完了额度，工具不会派发。此时正文为空，第二行输出 `1 0 4`，`result.reason` 为 `budget`。若开启 token 上限却拿不到总用量，会得到 `usage_missing`。`tokens=None` 表示总量未知。若重试中只有第一次上报 3 个 token，`reported_tokens` 仍为 3。对同一 `task_id` 保存最新累计量并核对执行顺序，不能把多份恢复结果相加。

有可靠的输入估算时，可给 `Agent(estimate_input=...)` 传入接收 `ModelRequest` 的同步函数，返回估算的输入 token 数。实际计费仍以服务端为准，框架保留真实超额数字。字符窗口和 token 预算使用不同单位。

## 流式输出

先取一个 `run`，再进入 `run.stream`。模型侧通过 `request.on_text` 发送增量，结束时仍需返回完整 `Reply`。

```python
import asyncio
from yawn_agent import Agent, Reply

class Writer:
    async def complete(self, request):
        parts = ["库存", "已更新。"]
        if request.on_text is not None:
            for part in parts:
                await request.on_text(part)
        return Reply("".join(parts))

async def main():
    chat = Agent(Writer()).session()
    run = chat.turn()
    async with run.stream("汇报进度") as events:
        async for event in events:
            if event.kind == "text":
                print(event.text, end="", flush=True)
    print()
    result = run.result
    if result and result.committed:
        print("已提交", result.text)

asyncio.run(main())
```

预览区逐段显示 `库存已更新。`。最终以 `run.result` 替换预览，避免把预览和完整回答重复发送。模型拒绝、后续纠偏或权限变化都可能使预览失效。结构化输出会关闭临时正文推送。

- 只做统计时，使用 `agent.session(on_event=observe)`。`observe(event)` 是同步函数，可记录 `kind`、`step`、`phase`、`tokens` 等元数据。耗时工作交给应用处理。
- 消费流直到结束才能观察终态和异常。提前离开 `async with` 会取消并等待仍在运行的生产任务。写工具可能已经执行，退出后仍要检查会话。
- 流式恢复使用新建的 `chat.turn()`，调用 `run.stream(answers={等待项ID: True})`。暂停后没有待回答项时传 `answers={}`。

## 运行中纠偏

收到新消息时，如果旧任务还在运行，可以把消息交给原来的 `run`。下面用事件模拟“用户在第一次请求发出后改了主意”，避免用固定延迟猜测时机。

```python
import asyncio
from yawn_agent import Agent, Reply

class Writer:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request):
        self.started.set()
        await self.release.wait()
        return Reply(request.messages[-1].text, tokens=2)

async def main():
    model = Writer()
    chat = Agent(model).session(scope="demo:7")
    run = chat.turn()
    task = asyncio.create_task(run.run("写三段"))
    await model.started.wait()
    receipt = run.steer("改成一句话", kind="correct", scope="demo:7")
    model.release.set()
    result = await task
    print(result.text, result.rounds, await receipt.wait())

asyncio.run(main())
```

输出 `改成一句话 2 processed`。第一次请求已经发生，仍然消耗预算。第二次请求读到了更正。

| `kind` | 用途 |
| --- | --- |
| `note` | 追加信息，允许当前工具提案继续 |
| `correct` | 改变任务方向，在派发前丢弃过时提案。已经发生的外部写入无法撤回 |
| `member` | 将其他成员的内容按同伴资料加入上下文 |
| `pause` | 在可暂停的位置保留检查点，之后用 `await chat.resume()` 继续 |
| `cancel` | 请求中断当前执行。需要继续时先检查是否有可恢复的检查点 |
| `revoke` | 撤销本次访问，清理会话中的私密内容。应用还需撤销持久授权和存档副本 |

控制类消息可以省略正文，例如 `run.steer(kind="pause", scope="demo:7")`。应用要认证发送人，并将消息路由给对应的活跃 run。若任务已结束，`steer` 会抛出 `ValueError`。输入积压或正文超限会抛出 `asyncio.QueueFull`。

文本回执从 `pending` 进入 `in_context`，模型成功处理后变为 `processed`。已进入上下文并随检查点保存的消息标为 `checkpointed`，恢复时无需重投。任务结束仍未消费的消息标为 `unconsumed`，应用应保留它，再决定是否重新投递。`processed` 只说明模型处理过输入。确认平台送达这次最终回答后，才调用 `await run.mark_delivered(result)`。

## 审批和写入对账

写工具最容易出错的场景是“目标端已经保存，但客户端没有收到响应”。下面的脚本模拟审批后写入一条预订，再故意断开连接。可以看到一次写入、一次核对和一次只生成回答的恢复。

```python
import asyncio
from yawn_agent import Agent, Reply, ToolCall, ToolContext, Wait, tool

records = {}  # 用进程内字典模拟可以按操作 ID 查询的目标服务

def reserve(sku: str, ctx: ToolContext) -> str:
    """预订一支笔。"""
    records.setdefault(ctx.operation_id, sku)
    raise ConnectionError("模拟写入后的连接中断")

class Clerk:
    async def complete(self, request):
        if request.messages[-1].role == "tool":
            return Reply("预订已核实。", tokens=2)
        call = ToolCall("proposal-1", "reserve", '{"sku":"blue"}')
        return Reply(tool_calls=(call,), tokens=3)

async def main():
    action = tool(
        reserve, writes=True, version="reserve-v1",
        confirm=lambda item: Wait("confirm", "预订一支蓝色笔？", "shop:7:blue:v1"),
    ).restrict(sku=["blue"])
    chat = Agent(Clerk(), tools=[action]).session(scope="shop:7")
    first = await chat.run("预订一支蓝色笔")
    assert first.reason == "waiting" and not records
    pending, = first.waiting
    print(pending.wait.prompt)

    # 这里模拟已认证用户同意，实际应用要等待真实审批。
    second = await chat.resume({pending.id: True})
    op = chat.uncertain
    assert second.reason == "unknown" and op is not None
    print(second.reason, len(records))

    if records.get(op.id) != "blue":
        print("证据不足，保留待核对状态")
        return
    chat.reconcile(op.id, outcome="success")
    final = await chat.resume(inference_only=True)
    assert final.task_id == first.task_id and final.dispatched == 1
    print(final.text, final.tokens, len(records))

asyncio.run(main())
```

```text
预订一支蓝色笔？
unknown 1
预订已核实。 5 1
```

这段代码里有三个用途不同的 ID。

| 标识 | 谁使用它 |
| --- | --- |
| `pending.id` | 宿主把用户的审批答复交还给对应等待项。`True` 同意，`False` 拒绝 |
| `pending.call.id` | 模型协议用来配对工具提案和工具结果 |
| `ctx.operation_id` 和 `op.id` | 指向同一次实际操作。写入时交给目标端，出错后用它查询和对账 |

**把示例换成真实服务时**

- 给会改变外部状态的工具声明 `writes=True`。`version` 是工具绑定的稳定版本，绑定改变时更新。`Wait` 的第三个参数要由应用根据身份、授权、具体目标和资源版本生成，示例只有一个固定目标。审批前向用户展示实际操作，并在恢复时重新检查。
- 会话级同步 `review(item)` 还可以返回 `Wait("ask", 提示, 引用)` 索取文本，或返回 `Wait("external", 提示, 引用)` 等待外部结果。这两类等待项用字符串答复。可能有多个等待项，恢复后仍要检查 `result.reason`。
- 目标端应在同一事务内按操作 ID 去重、执行变更并保存可查询的结果。上面的字典仅在当前进程内有效。重新发起独立任务会得到新的操作 ID，跨任务重复提交还需要自己的业务去重键。
- **结果不明时先查目标，切勿直接重发。** 确认成功用 `outcome="success"`，能证明没有执行才用 `"not_executed"`，证据不足就保留 `"unknown"`。超时、连接中断和暂时查不到记录都不能单独证明没有执行。写工具只有在确定失败时才返回 `ToolOutput(..., status="failed")`。
- `inference_only=True` 会禁用这次恢复中的工具，适合写入已核实、只差最终回答的情况。若还有外部结果待回填，先处理等待项。正常恢复仍会重新检查授权和预算。

## 保存和恢复

当前检查点使用格式 3。请先用原版本完成或对账旧待办。恢复后按 `session.recovery` 确定下一步，参见[迁移说明](../releases/0.7.0rc9/migration.md)。

先分清两种数据。`chat.snapshot()` 保存已提交会话和待办的标识。`chat.checkpoint` 保存未完成任务的执行位置、审批项、已用额度和写入凭据。只有会话快照时，无法继续一个待审批任务。

下面在审批期间将两份数据转成 JSON，交给一个新会话继续。用集合演示同一检查点只能领取一次。示例中只有一个进程，所有数据都来自刚刚创建的演示会话。

```python
import asyncio
import json
from yawn_agent import Agent, Checkpoint, Reply, ToolCall, Wait, tool

def read_price() -> str:
    """查询本店报价。"""
    return "3 元"

class Clerk:
    async def complete(self, request):
        last = request.messages[-1]
        if last.role == "tool":
            return Reply("报价为 " + last.text)
        return Reply(tool_calls=(ToolCall("q1", "read_price", "{}"),))

def review(item):
    return Wait("confirm", "允许查询内部报价？", "shop:7:price:v2")

async def main():
    agent = Agent(Clerk(), [tool(read_price, version="price-v2")])
    chat = agent.session(scope="shop:7", review=review)
    first = await chat.run("查一下报价")
    pending, = first.waiting
    state = chat.checkpoint
    assert state is not None
    record = json.dumps(chat.snapshot())
    raw = state.dumps(lambda cp: cp.scope == "shop:7" and not cp.writes)
    available = {("shop:7", state.id)}
    chat.discard()  # 演示移交，原会话放弃这个已导出的待审批任务

    def claim(scope, checkpoint_id):
        key = (scope, checkpoint_id)
        if key not in available:
            return False
        available.remove(key)
        return True

    saved = Checkpoint.load(raw, claim)
    restored = agent.session(scope="shop:7", review=review,
                             snapshot=json.loads(record), checkpoint=saved)
    result = await restored.resume({pending.id: True})
    print(result.text, result.task_id == first.task_id, result.rounds)

asyncio.run(main())
```

输出 `报价为 3 元 True 2`。恢复会创建新的执行对象，沿用原 `task_id` 和累计消耗。没有待办的普通会话只需在空闲时保存 `snapshot()`，再用 `agent.session(scope=原范围, snapshot=记录)` 重建。

**跨进程恢复的操作顺序**

1. 给会话绑定稳定、非空、受应用控制的 `scope`。将业务进度、会话快照、未决检查点和共享账本关联保存。导出前用 `checkpoint.dumps(accept)` 审查整个检查点，尤其是工具参数、附件引用和私密消息。示例中的简化条件只适合这些固定的演示数据。
2. 需要承受写入期间进程崩溃时，给 `agent.session(persist=...)` 绑定同步持久化函数。它接收 `Checkpoint`，成功提交后返回 `None`。框架会在写工具派发前记录未知状态。应用还需处理任务完成、旧记录失效，以及对账后新检查点的保存。持久化失败时核实存储中最后一次成功提交的位置。
3. 只加载可信、完整、仍有效的记录。`Checkpoint.load(raw, claim)` 调用 `claim(scope, checkpoint_id)`。生产系统要在持久存储里原子领取当前版本，拒绝重复领取、过期和撤权的旧副本，并阻止旧实例继续写入。进程内集合不能提供跨进程互斥。
4. 重建时绑定相同归属、工具版本、守卫类型和共享账户，重新检查当前访问权。用过单次配置的任务通过 `chat.turn(output=..., context=..., budget=..., allowed_tools=...).resume(answers)` 重新绑定。预算只能收紧。发现 `chat.uncertain` 时先对账。
5. `chat.discard()` 放弃已知状态的待办并保留历史。`chat.clear()` 清空会话并使旧执行失效。已有未知写入时两者都不能绕过对账。若写入中发生清空或撤权，检查点可能只剩 `reconciliation_only` 凭据。核实、保存结果并放弃该任务，不能继续恢复原私密上下文。

框架无法让外部写入、宿主数据库提交和平台送达同时生效。包含 SQLite 领取、文件移动、断线核验和交付的完整流程见[文件整理示例](../../examples/organize.py)。

### 外部结果交回后再次中断

先把外部结果和操作 ID 写入自己的可信记录，再向当前任务提交。以下示例只模拟记录，不产生外部写入。在 `resumed` 事件上暂停，随后再次恢复。由于配置了投影，检查点不能保存投影前的原文。

```python
import asyncio
from yawn_agent import Agent, Reply, ToolCall, Wait, tool

@tool(writes=True, version="orders-v1")
def save():
    raise AssertionError("由宿主执行")

class Offline:
    async def complete(self, request):
        if request.messages[-1].role == "tool":
            assert request.messages[-1].text == "已保存"
            return Reply("完成", tokens=2)
        return Reply(tool_calls=(ToolCall("p", "save", "{}"),), tokens=3)

async def main():
    def observe(event):
        if event.kind == "resumed" and not run.result:
            run.steer(kind="pause", scope="orders")

    def project(item, result):
        assert result.content == "saved"
        return "已保存"

    chat = Agent(Offline(), [save], project=project).session(
        scope="orders", on_event=observe,
        review=lambda item: Wait("external", "等待结果", "order/1"),
    )
    pending, = (await chat.run("保存")).waiting
    ledger = {pending.id: "saved"}
    run = chat.turn()
    paused = await run.resume(ledger)
    assert paused.reason == "paused" and chat.recovery == "redeliver"
    answers = {p.id: ledger[p.id] for p in chat.checkpoint.waiting if p.redeliver}
    result = await chat.resume(answers)
    assert result.completed and result.committed and result.tokens == 5
    assert result.writes[0].id == pending.id
    print(result.text)

asyncio.run(main())
```

未配置投影时，已收到的字符串可随受保护检查点保存。若 `chat.recovery == "resume"` 且没有其他新答复，直接执行 `await chat.resume()`。业务账本应加密或限制访问。撤权后禁止重新投递给原身份。

## 多成员协作

如果业务明确要求收集指定席位的决定，使用 `SessionGroup(sessions)` 直接编排。下面让仓库和客服各自审核一笔预订。假设客服拿到的报价版本已经过期，应用只接受仓库的决定。两次推理都应计费。

```python
import asyncio
from yawn_agent import Agent, Budget, Message, Reply, SharedBudget, SessionGroup, WorkerPool

class Reviewer:
    async def complete(self, request):
        facts = [m.text for m in request.messages]
        if "内部库存 12 支" in facts:
            return Reply("库存充足", tokens=2)
        return Reply("报价可用", tokens=2)

async def main():
    account = SharedBudget(Budget(rounds=4, tokens=20))
    agent = Agent(Reviewer())
    group = SessionGroup(
        {name: agent.session(scope=f"shop:{name}", shared=account)
         for name in ("仓库", "客服")},
        pool=WorkerPool(lambda: (2, 1), max_waiting=8),
    )
    await group.tell("订单 42，蓝色笔 2 支")
    await group.tell("内部库存 12 支", to=["仓库"])

    views = {"仓库": (5, "库存表第 5 版"), "客服": (2, "报价表第 2 版")}
    latest = {"仓库": 5, "客服": 3}
    accepted = {}

    def accept(name, result):
        if result.reason != "stop" or views[name][0] != latest[name]:
            return False
        accepted[name] = result.text
        return None

    results = await group.collect(
        {"仓库": "能发货吗？", "客服": "报价有效吗？"},
        context=lambda name: (Message("user", views[name][1]),),
        on_result=accept,
        timeout=5,
    )
    for name, result in results.items():
        print(name, result.reason, result.committed)
    print(accepted, account.tokens)
    assert [m.text for m in group["客服"].messages] == ["订单 42，蓝色笔 2 支"]

asyncio.run(main())
```

```text
仓库 stop True
客服 rejected False
{'仓库': '库存充足'} 4
```

客服仍持有之前收到的公共订单。过期的决定没有写入它的记忆。下一步只需更新客服的资料并单独向它提问。

**传递信息。** `tell` 默认广播给当前成员。定向发送用 `to=["仓库"]`。空闲成员直接记入历史，运行中的成员收到补充消息，返回字典只包含后者的回执。对频繁更新的资料，使用 `context` 按成员生成获准查看的临时内容。`group.join(name, session)` 添加空闲会话，`group.leave(name)` 让成员退出。同名重入要重新绑定授权与资料。

**接受决定。** 无需逐份提交时可以省略 `on_result`，框架在汇总复核后提交通过的回答。提供回调时，先判断 `reason`，回调也会收到失败结果。对成功回答，同步返回 `None` 表示接受，`False` 表示拒绝并撤销本轮记忆，`True` 表示接受且已经实际交付。不能用 `async def` 实现这个回调。拒绝回答不会退还模型费用，也不会撤销写工具的外部操作。

**控制并发。** 示例的池允许总共 2 个任务、同一键 1 个任务，最多另排队 8 个。对同一成员的任务应顺序提交。带 token 总额的共享账户会串行核算模型请求，以免并发花掉同一份余额。`timeout` 覆盖排队、执行和回调前复核，汇总复核另有一个等长窗口。同步回调和取消清理可能让实际等待更久。

**重启后只补未决任务。** 在接受决定的同一事务内，应用应核对授权与资料版本，保存业务任务 ID、决定、消费进度、`group.snapshot(only=[name])` 和共享账户状态。整队空闲后可用 `group.snapshot()`。带时限的共享账户需要等活跃任务结束再导出。恢复时只调用一次 `SharedBudget.restore(data, limit=当前上限)`，把同一对象交给各成员。已接受的决定从业务记录读取。即使汇总复核因超时隐藏了正文，先前的提交也可能已经完成。详见[团队提交和恢复](../api/team.md)。

## 接入已有应用

如果应用已经有原生消息格式、自己的工具协议和提交事务，可以用 `RunPlan` 让框架推进推理和工具批次，保留应用原有的消息所有权。下面模拟已有报价系统，`transcript` 由应用维护。

```python
import asyncio
from yawn_agent import AgentRun, Budget, Reply, RunPlan, ToolCall, ToolOutput

async def main():
    transcript = [{"role": "user", "content": "查报价"}]

    async def complete(step):
        last = transcript[-1]
        if last["role"] == "tool":
            return Reply("报价为 " + last["content"], tokens=2)
        return Reply(tool_calls=(ToolCall("p1", "price", "{}"),), tokens=2)

    def preflight(item):
        return item.call.name == "price" and not item.arguments

    async def execute(item):
        return ToolOutput("3 元")

    def replay(reply, outputs):
        for call, text in zip(reply.tool_calls, outputs, strict=True):
            transcript.append({"role": "tool", "id": call.id, "content": text})

    plan = RunPlan(complete=complete, preflight=preflight, execute=execute,
                   replay=replay, budget=Budget(rounds=2))
    result = await AgentRun(plan).run()
    if result.reason == "stop":
        transcript.append({"role": "assistant", "content": result.text})
        print(result.text, result.rounds)

asyncio.run(main())
```

这个应用的简化格式只保留工具结果和 ID。使用实际供应商协议时应按协议回填完整提案和对应结果。配套推理适配器提供 `replay_batch`。`preflight` 只做纯校验。`execute` 在授权后执行，`replay` 按原顺序回填已经结算的部分。

原生推理请求需传递 `step.current`、`step.remaining_tokens` 和 `step.max_output_tokens`，并在重试前更新余额和授权。`step.settled_tools` 可用于判断此前哪些工具已成功执行并回填。应用自己处理审批、恢复、历史提交和交付。只有模型调用格式不同、仍想让框架管理会话时，实现 `complete(request)` 就足够了。

## 排查未完成的任务

先检查 [`chat.recovery`](../api/core.md#agentsessionrecovery)、`chat.uncertain`、`chat.checkpoint` 和业务提交记录，再决定能否重试。不要只根据 `result.text` 是否为空做判断。建议记录 `task_id`、`reason`、`phase`、`committed`、`rounds`、`attempts`、`tokens`、`dispatched`。`rounds` 统计推理轮次，`attempts` 统计已报告的传输尝试次数，`dispatched` 统计真正派发的工具次数。

| 看到的现象 | 建议操作 |
| --- | --- |
| `recovery == "discard"` | 确认已无未知写入，放弃旧引用或只供对账的凭据，重读状态 |
| `recovery == "clear"` | 会话代次已失效。核对宿主权限后清空，身份改变时另建会话 |
| `stop` | 普通会话检查 `committed`，结构化任务取 `require()`。平台送达另行确认 |
| `stopped` | 工具要求停止。核实工具结果和业务状态，可能没有最终助手消息 |
| `waiting` 或 `paused` | 检查 `waiting` 和检查点，用新一次执行恢复同一任务 |
| `unknown` 或会话有 `uncertain` | 先按操作 ID 核实目标端。没有证据时保持阻塞 |
| `budget` 或 `usage_missing` | 查累计额度和供应商计量。缺失用量不能当作零，也不能靠恢复重置额度 |
| `context_limit` | 固定指令、必要输入或未完成交换放不进窗口。缩短资料、压缩工具结果或调整窗口 |
| `invalid_calls` 或 `invalid_output` | 核对工具名、参数、输出字段、校验规则和纠错额度 |
| `timeout`、`cancelled`、`failed` 或 `unavailable` | 看失败阶段和已派发次数，核实写入、检查点和已接受决定后再选恢复或重新开始 |
| `revoked` 或 `rejected` | 不向原收件人发送隐藏内容。复查当前权限、业务记录及资料版本 |
| `queue_full` | 宿主减少并发提交，保留未接收的任务，等待容量恢复 |
| `Run consumed or session busy` | 等当前任务结束，使用新的 `chat.turn()`。有待办时先处理原任务 |
| `Missing or mismatched checkpoint` | 对照原作用域、预算、工具选择、输出约束、共享账户与守卫，确认检查点仍可用 |

直接调用遇到外部取消、超时、模型或应用异常时可能抛出异常。下面演示如何保留失败阶段和已经产生的费用。真实应用在记录后按自己的错误策略处理，外部 `asyncio.CancelledError` 应在清理后继续向上传播。

```python
import asyncio
from yawn_agent import Agent, ModelError

class Offline:
    async def complete(self, request):
        raise ModelError("unavailable", tokens=3, attempts=2)

async def main():
    run = Agent(Offline()).session().turn()
    try:
        await run.run("查库存")
    except ModelError:
        failure = run.result
        if failure is None:
            raise
        print(failure.reason, failure.phase, failure.rounds,
              failure.attempts, failure.tokens)

asyncio.run(main())
```

输出 `failed inference 1 2 3`。这次失败发生在推理阶段，1 轮推理里有 2 次传输尝试，已报告的 3 个 token 仍计入账本。

原始异常正文、请求、工具参数、快照和堆栈都可能含有私密信息。对用户只展示经过审核的提示和可供查询的业务编号。

## 继续阅读

| 场景 | 直接看代码 |
| --- | --- |
| 大型日志分段、引用证据、纠错 | [investigate.py](../../examples/investigate.py) |
| 文件整理、审批、SQLite 领取、写后断线 | [organize.py](../../examples/organize.py) |
| 分角色审核和部分证据缺失 | [team_review.py](../../examples/team_review.py) |
| 多轮讨论与定向交接 | [roundtable.py](../../examples/roundtable.py) |
| 隐藏身份、暗票、成员退出和断点续局 | [werewolf.py](../../examples/werewolf.py) |

狼人杀使用第 4 版存档。旧游戏须由原版本完成。重新接管要保持原种子、规则、模型配置及存储目标，独占新版本后旧进程不得继续写入。从源码仓库根目录执行 `& $python -I -X utf8 examples/werewolf.py --seed 7` 即可离线跑完一局。更多细节见 [API 与 rc9 迁移说明](../releases/0.7.0rc9/migration.md)、[架构与故障边界](../architecture/lifecycle.md)和[本地 MCP 工具接入](../../integrations/yawn-agent-mcp/README.md)。

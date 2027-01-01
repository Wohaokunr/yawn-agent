# yawn-agent

Python 3.10+ 的异步智能体开发库。核心只依赖标准库。模型、业务授权、持久化和最终交付由应用提供。

**[预发布版 0.7.0rc9](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc9)** · [安装与指南](docs/guide/README.md) · [API](docs/api/README.md) · [从 rc7 或 rc8 迁移](docs/releases/0.7.0rc9/migration.md) · [English integration notes](docs/guide/advanced.md)

## 第一次问答

用 `python -m pip install yawn-agent==0.7.0rc9` 安装到当前虚拟环境。下面的程序离线运行。换成自己的模型时，实现同一个 [Model.complete](docs/api/model.md#modelcomplete) 协议。

```python
import asyncio
from yawn_agent import Agent, Reply

class Echo:
    async def complete(self, request):
        return Reply(request.messages[-1].text)

async def main():
    agent = Agent(Echo())
    answer = await agent.run("你好")
    print(answer.text)

asyncio.run(main())
```

## 需要保留什么

| 要做的事 | 入口 | 调用方保留 |
| --- | --- | --- |
| 独立问答 | `await agent.run(text)` | 一份可复用的 `Agent` 定义 |
| [追问、审批或写入](docs/guide/README.md#审批和写入对账) | `chat = agent.session(scope=user_id)` 后调用 `await chat.run(text)` | 每个身份和可见范围各一份 `AgentSession` |
| [只让本轮返回指定类型](docs/guide/README.md#结构化回答和自动纠错) | `(await chat.run(text, output=Order)).require()` | 原会话，下一轮恢复默认输出 |
| [流式输出、纠偏、取消](docs/guide/README.md#流式输出) | `turn = chat.turn()` 后使用 `async with turn.stream(text) as events` | 一次性的 `AgentRun`，结束后查 `turn.result` |
| [并发和限流](docs/guide/README.md#独立并发) | `await pool.map(agent.run, prompts)` | 可跨批次共用的 `WorkerPool` |
| [向指定席位广播、收集和接纳](docs/guide/README.md#多成员协作) | `await SessionGroup(chats).collect(prompts, on_result=accept)` | 原来的会话。需要增删席位时保留组 |
| [负责人自主委派](docs/guide/README.md#第一支团队) | `await team.run(goal)`，连续协作或写入用 `thread = team.session()` | `Team` 保存授权关系，`TeamSession` 保存成员私有会话和共享账本 |
| [接入宿主的推理与工具流程](docs/guide/README.md#接入已有应用) | `await AgentRun(plan).run()` | `RunPlan` 使用宿主自己的上下文、检查和回填 |
| [按时步收集意图并统一结算](docs/api/simulation.md) | `await simulation.run(steps)` | `Simulation` 保存世界进度和参与者记忆 |

## 三种多人调用

以下片段使用上面的 `agent`，在异步函数中执行。

```python
from yawn_agent import SessionGroup, Team, WorkerPool

pool = WorkerPool(lambda: (2, 1))
prompts = {"甲": "核对来源", "乙": "检查日期"}
answers = await pool.map(agent.run, prompts)

chats = {k: agent.session(scope=k) for k in prompts}
group = SessionGroup(chats, pool=pool)
await group.tell("本轮只核对事实")
decisions = await group.collect(prompts)

editor, writer = Agent(name="编辑"), Agent(name="作者")
team = Team([editor, writer], leader=editor, model=agent.model,
            peers={"编辑": ["作者"]}, pool=pool)
thread = team.session()
draft = await thread.run("写一份通知")
revision = await thread.run("缩成一句话")
```

`map` 遇到异常会清理其余工作再抛出。`collect` 按席位保留成功、失败和接纳情况。`Team` 允许模型通过工具请求协助，实际委派由模型决定。上面的回声模型只会原样返回输入。可执行的嵌套委派见[通知示例](examples/editorial.py)。省略整份授权表时允许所有可选项，显式提供 `peers` 或 `allowed_tools` 时该表缺少的成员没有对应权限。

## 失败后怎样继续

写入必须保留会话。执行退出后读取 [`chat.recovery`](docs/api/core.md#agentsessionrecovery) 或 `thread.recovery`。审批使用 `await chat.resume(answers)`，已有未知写入时先用 `chat.uncertain.id` 向目标端核实，再 `chat.reconcile(...)`。恢复沿用原任务 ID 与累计消耗，产生新的运行 ID。旧的待办只能领取一次。

回答完成、记入历史和送达外部渠道是三件事。检查 `result.completed` 与 `result.committed`，实际交付后才可调用 `await turn.mark_delivered(result)`。应用负责按身份隔离回调和存储、原子领取持久检查点、对账及业务幂等。参见[运行时序](docs/architecture/lifecycle.md)和[恢复协议](docs/api/recovery.md)。

## 开发与许可

`uv build` 构建源码包与 wheel。安装后可离线运行 `python -m unittest discover -s tests` 与 `python scripts/check_docs.py --examples`。可选适配器见 [yawn-agent-inference](integrations/yawn-agent-inference/README.md) 和 [MCP stdio](integrations/yawn-agent-mcp/README.md)。

[中文项目文档](docs/README.md) · [架构](docs/architecture/overview.md) · [变更记录](CHANGELOG.md) · [Apache-2.0](LICENSE) · [来源](ORIGIN.md)

# 从 rc5 迁移到自主协作

[快速上手](../guide/README.md#11-多智能体协作) · [Team API](../api/team.md) · [可运行通知示例](../../examples/editorial.py)

本页对应 [YawnAgent 0.7.0rc7](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7)。使用预发布版核心 wheel 即可运行团队，也可以按照[安装步骤](../guide/README.md#1-第一个-agent)从源码构建。

## 删除应用里的转发工具

原先应用为作者创建资料员会话，把调用 `collect` 的转发工具注册给作者，再替编辑转交审阅意见。现在只声明联系范围。下面的 `lookup` 是现有 `@tool` 工具，`model` 是应用已经创建的模型。

```python
from yawn_agent import Agent, Team

async def edit(model, lookup, goal):
    source = Agent(name="资料员", tools=[lookup], peers=[], instructions="只报告核实的事实。")
    writer = Agent(name="作者", peers=[source.name], instructions="撰稿，按评语核实并修订。")
    editor = Agent(name="编辑", peers=[writer.name], instructions="审稿，有疑点就退修。")
    return await Team(model=model, members=[editor, writer, source], leader=editor).run(goal)
```

- 把只能由特定成员使用的工具放到该成员的 `tools`。不要为了转发把全部工具挂到负责人名下。将自定义的 `ask_team` 工具改名或删除，这个名称由协作工具保留。
- 用 `description` 描述允许队友了解的能力。`instructions`、个人历史与工具回填仅提供给该成员。工具或模型闭包里已有的全局状态不会自动隔离。
- 使用 `on_event=events.append` 查看请求、回复、工具调用和结束原因。将业务证据留在任务自己的工具或数据源中。不能靠事件条数、模型推理次数或一句“已核实”验收。
- 若成员交付需要指定数据结构，设置 `output=Structured(...)`。若负责人的最终候选未满足业务条件，让 `check(result)` 返回可展示的阻碍。详见[潮闸关卡](../../examples/level.py)。
- 一次性 `agent.run`、`team.run` 面向无写入任务。涉及写入、审批或对账时先保留 `thread = team.session()`，再执行 `await thread.run(goal)`。等待期间保留宿主对检查点和外部结果的所有权。检查 `thread[name].recovery`，已完成的写入不能靠重新发起目标来恢复。

## 保留已有业务约束

| 已有入口 | 迁移方式 |
| --- | --- |
| `Agent(model, tools).session()`、`AgentRun`、`RunPlan` | 现有参数仍可用。单独运行仍需模型。团队成员可省略模型并继承团队默认值 |
| `Team(sessions).tell/collect` | 指定席位投票、定向广播、显式提交继续使用原接口。`ModelError("timeout")` 现在归类为 `timeout` |
| `AgentRun.child` | 继续用于父运行授予已有工具的严格子集。具有独立权限的同事通过成员定义加入团队 |
| `ready_tasks`、`run_team` | 已有明确依赖、持久化领取或固定审批环节可保留宿主调度。去掉仅用于代替模型选择下一位协作者的分支 |
| `InferenceModel(client)` | 借用连接的方式不变。新建连接可使用 [openai_model](https://github.com/Wohaokunr/yawn-agent/blob/1b81da3575a962847feb5418b59b227fb4982797/integrations/yawn-agent-inference/README.md) |

不要混用两种团队构造参数。已有待办仍应由原会话及其绑定的检查点处理。自主协作不会导入其他身份的历史，也不会在进程重启后自动重建等待关系。

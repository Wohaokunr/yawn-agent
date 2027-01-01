# 从 0.7.0rc4 迁移到 0.7.0rc5

[版本档案](../README.md) · [使用指南](../../guide/README.md) · [API 参考](../../api/README.md)

## 升级顺序

1. 停止新任务领取。按宿主业务编号清点已交回的外部结果、未决审批、未知写入和待发消息。在原环境核实并完成或明确放弃旧任务，保留目标端操作凭据。对于 rc4 已丢失的答复，只能从宿主或目标端取证。
2. 备份与原版本匹配的宿主代码、业务记录、依赖清单与制品。核心检查点从格式 1 升至 2。旧格式在调用 `claim` 前被拒绝，不提供伪造版本号的迁移。会话与共享账户各自的格式仍为 1，恢复关联待办时仍需匹配版本和 ID。狼人杀第 4 版存档独立于框架格式，旧局使用原示例结束。
3. 仅使用模型协议的应用可以独立安装 `yawn-agent 0.7.0rc5`。完整推理栈使用 `yawn-agent-inference 0.7.0rc3` 和 `yawn-inference 0.1.14`。Python 版本仍为 3.10 至 3.x。核心无第三方运行依赖。
4. 验证静态类型、授权回调、结果投影、写入幂等及持久记录，再开放任务领取。回退时停止新消费者，处理新版本未决事项，将程序、依赖和兼容业务数据作为一组恢复。回退不撤销已经发生的操作。

## 接口和行为

| rc4 调用方 | rc5 调整 |
| --- | --- |
| 用 `chat.checkpoint is not None` 判断能否继续 | 先读 [`chat.recovery`](../../api/core.md#agentsessionrecovery)。它提供当前操作建议，实际继续前仍检查绑定、授权和余额 |
| 在异常后重新提交上次全部答复 | 检查当前版本。已答复的项随恢复移交，禁止覆盖。`Pending.redeliver` 要求按原 ID 重交结果字符串。任何重交均不得重复执行外部写入 |
| 只给未执行的工具绑定稳定版本 | 所有待办和受保护交换内工具都必须稳定绑定。保持原先的投影配置和授权种类。工具定义的版本须覆盖资源及实现变更 |
| 对 `inference_only=True` 同时传答复 | 两种操作互斥。先完成外部回填或核实未知写入。只推理模式可舍弃符合条件的本地后缀 |
| 直接读取 `store.project(item, output)` | 改为 `await store.project(item, output)`。传入 `Agent(project=store.project)` 的代码无须调整。自定义同步投影仍受支持 |
| `ToolContext` 位置参数 | 第四个公开参数为 `current`。内部进度回调仅限关键字，由派发器注入。正常工具不自行构造此对象 |
| 通过 `bool(result.writes)` 判断业务成功 | 逐项检查 `status`。即使未绑定 `persist`，明确失败的写工具也有 `not_executed`。进入工具执行器后参数对象构造失败不会调用业务函数 |
| 把结果正文非空视为完成 | `result.completed` 只指最终输出。另查 `committed` 与交付记录。结构失败可读 `issue`、`repairs` |
| 把多次恢复的费用相加或把未知计零 | 按 `task_id` 维护累计值，用 `run_id` 关联本次执行。缺报时 `reported_tokens` 仅为下界。模型端口可通过同名仅关键字参数提供已知部分 |
| 结束时重投全部未处理输入 | `checkpointed` 已在可恢复上下文中。`unconsumed` 才需要核对重投。进程内回执不能替代宿主的可靠消息记录 |
| 在同一个排队席位上另行启动会话 | 等待原收集完成，或由调用方预先安排独立会话。超出空闲收件人留存上限的广播会在提交前失败 |
| 假定任何控制都取消后续工具 | 普通未入场提案可重新生成。已开始批次在暂停时保留尚未派发项。纠偏、取消、撤权的语义见[生命周期](../../architecture/lifecycle.md) |

## 常见代码变化

普通聊天保持 `await agent.session().run("你好")`。保留原业务函数时，仍使用 `save_tool = tool(save, writes=True, version="1")`。仅用作工具的函数可直接声明配置。

```python
from yawn_agent import ToolContext, tool

@tool(writes=True, version="1")
async def save(name: str, ctx: ToolContext) -> str:
    return await repository.save(name, operation_id=ctx.operation_id)
```

示例中的 `repository` 由宿主绑定，目标端负责授权、按操作 ID 执行幂等事务和提供查询。不同任务间要另设业务去重键。

在 rc4 中，调用方常用 `if chat.checkpoint: await chat.resume(answers)`。下面的函数只处理已经核实过的两类接管操作。`external_results` 是此前已落库的外部结果，`answers` 只包含这一轮待答项。

```python
async def continue_task(chat, answers, external_results):
    if chat.recovery == "redeliver":
        answers = dict(answers)
        for pending in chat.checkpoint.waiting:
            if pending.redeliver:
                answers[pending.id] = external_results[pending.id]
    elif chat.recovery != "resume":
        raise RuntimeError(chat.recovery)
    return await chat.resume(answers)
```

缺少外部结果时让查找失败，先核对目标。异常后重新读取会话，不能还原旧检查点。需要重绑动态约束时改用 `chat.turn(output=..., context=...).resume(answers)`。可运行示例见[保存和恢复](../../guide/README.md#13-暂停与恢复)。

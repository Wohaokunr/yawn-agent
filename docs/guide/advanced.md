# 把 Agent 接入长期服务

一次任务直接传 `Route`。需要在相同事件循环内跨请求复用连接时，参考[长期服务示例](README.md#16-长期运行的服务)。服务负责启动 `Client`、在停服时停止接单、等待流和在途任务结束、关闭客户端。用 `InferenceModel(client)` 注入。外部自定义模型也由服务负责关闭。

## 用户、会话与提交

为每个用户和授权范围保留独立的 `agent.session(scope=..., current=...)`。同一会话同一时刻只能有一个所有者。只有通过应用的身份校验才可访问历史、审批和回执。跨进程要在服务自己的存储中实施互斥和撤权。不要共享可变消息列表、`Endpoint` 或单次执行句柄。

| 业务问题 | 判断依据 |
| --- | --- |
| 有完整答案吗 | `result.completed`。结构化输出再用 `result.require()` |
| 这次历史可供下一轮读取吗 | `result.committed`。显式收集时还取决于接纳决定 |
| 已经送到外部平台了吗 | 等平台确认，用原句柄 `await run.mark_delivered(result)`。跨进程另存投递凭证 |
| 是否已经发生写入 | 查 `result` 中的写入证据和 `session.uncertain`，必要时向目标系统对账。任务中断也可能已经落库 |
| 要继续哪一个任务 | 看 `session.recovery` 和 `session.checkpoint`。任务 ID 跨恢复保留，单次运行 ID 每次更新。按任务 ID 覆盖累计消耗，不能累加多份快照 |

`waiting` 和 `paused` 留下检查点。`stopped` 结束工具调度，未必有最终答复。`budget`、`usage_missing`、`context_limit` 表示资源或输入限制。`cancelled`、`revoked` 为控制结果。外部取消、超时、回调及模型异常可以直接向调用者传播，异常后也要查看恢复状态。

## 流、控制和权限

只显示文字用 `on_text`，异步回调的等待直接形成背压。需要过程事件和干预时，先用 `run = session.turn()`，进入 `async with run.stream(message) as events`，再逐个读到终止事件。文字及状态共用 32 个缓冲位置，收尾通知可继续入队。提前退出会取消并等待生产者。检查 `run.result` 后再交付。不要把预览片段当作可靠记录。

- `on_event` 接收元数据，`run.events` 有界保留最近事件。跟踪时使用任务、执行、父执行、轮次和调用 ID。提供方 ID 不可信。不要记录消息、工具参数、鉴权数据或私有续接。
- `run.steer(text, scope=..., kind="note")` 添加输入，`correct` 使过期提案不能执行，`member` 表示非可信成员信息。`processed` 表示输入已进入成功的模型响应。宿主仍需接回 `unconsumed` 的内容。只有经认证的所有者能发出暂停、撤销和取消指令。
- `allowed_tools` 是上限。`discover()` 查看目录，`activate("files")` 切换下一轮可见分组。`permit(call)` 判定单次执行，`current()` 判定整个会话的即时访问权。自定义传输在排队、协议回退和重试后要再次检查 `request.current`。
- `dry_run=True` 仍会调用真实模型。`planned`、`checks` 只反映提议和纯预检，跳过实际派发、审批、回填和会话提交。不能据此授予下次执行权限。

## 工具和数据边界

轻量同步函数默认在事件循环中运行。阻塞读取应明确使用线程执行，并限制同时占用的线程。`parallel_safe=True` 只用于相邻、独立、不会终止任务的读操作。写入严格串行，受权限、缓存或投影约束的执行也会按条件串行。`ToolLimits` 控制单批和并行宽度，`WorkerPool` 限制应用工作数，推理库的 `RequestQueue` 负责实际出口。不同上限解决不同问题，避免在同一出口重复等待。

`tool(fn)` 可以保留原函数。`Annotated` 描述参数，`ToolContext` 从模型可见参数中移除，在执行时注入。`restrict` 同时收窄 Schema 和实际校验。工具接受支持的嵌套 dataclass、同类枚举、列表和可选参数。默认值只填缺失字段。递归结构、含糊的联合和不受支持的约束会在注册时被拒。构造器应无副作用，也不能更改获批字段。`Structured` 会再次校验最终文本，默认最多修复一次，修复时关闭工具。

- `agent.context` 每轮提供即时输入，`project` 将原始结果投影为获准的短文本。`ContextWindow` 约束本轮视图，`history_chars` 按完整轮次限制已提交历史。超大轮次可能整轮丢弃。两者都不能替代检查点。`anchored_window` 的锚点按授权范围保存。`compact_tools` 缩短旧结果后可通过 `step.forget_reads` 允许重新读取。
- 只将可重复读取的内容交给 `ReadCache`。无法产生可信键时作废历史读取，失败结果标记 `cacheable=False`。大结果用 [Results](../api/context.md#results) 隔离私有目录、所有者、版本、过期时间和实时授权。撤销存储时也撤销相关存档。见[大文件取证测试](../../tests/scenarios/investigate.py)。
- `await ctx.progress(done, total, "read")` 上报有限次数的数值进展，阶段名不含敏感信息。显式返回 `ToolOutput` 区分成功、可重试、确定失败和状态未知。

## 审批与写入

用 `@tool(writes=True, version="1")` 标明副作用。直接配置 `confirm` 时已隐含写入。工具确认或会话 `review` 由一个地方决定。`Wait` 的 `confirm`、`ask`、`external` 分别等待布尔选择、文本回答和外部结果。引用应绑定身份、授权范围、目标及数据版本。

1. 宿主对用户回复验明身份，持久保存外部执行结果。用 `session.resume({pending.id: answer})` 提交，允许分批答复。`redeliver` 要求在原待办 ID 下重交已取得的结果，不能重做业务操作。
2. 工具把 `ctx.operation_id` 传给目标端作为幂等键。相同任务后续轮次只换模型调用 ID 不能重做已结算的写入。同批中明确提交的两个位置仍可能代表两次写入。
3. 遇到超时、撤权、取消或输出投影失败，先确认写入是否完成。读 `op = session.uncertain`，用 `op.id` 查目标系统。核实后 `session.reconcile(op.id, outcome="success")` 或 `"not_executed"`。没有证据时保留 `"unknown"`。`reconciliation_only` 只允许对账和放弃。
4. `resume()` 恢复前重查绑定和权限。没有外部交接待办、只需模型总结时可选 `inference_only=True`。`discard()` 放弃已知状态的待办并保留旧历史。撤权后由宿主清除历史并撤销持久副本，未对账的写入必须先解决。

自有执行器可按轮维护 `WriteLedger`。授权后基于规范化参数计算 `call_key`，`claim` 返回旧结果或预留操作，冲突会抛 `WriteInProgress`。只有领取者能 `record` 结果，最后在 `finally` 中 `release`。这只协调一个事件循环，目标端仍需处理重复投递。参见[故障注入测试](../../tests/scenarios/organize.py)。

## 保存与领取

- 在空闲边界保存 `session.snapshot()`、待办 `Checkpoint.dumps(accept)` 以及共享账户快照。`accept` 审查所有字段，包括工具参数和附件引用。持久化前声明稳定工具版本，语义变化时升级。未声明版本会提示本次注册绑定无法跨进程重建。
- 只有可信来源才可交给 `Checkpoint.load(source, claim)`。存储必须按原 scope 和当前快照 ID 原子领取一次。领取、替换、清除和撤权后拒绝旧副本。转移所有权后不能再使用内存原件。再次暂停要保存新版本。按账户 ID 只恢复一次共享账本。
- 恢复要重新绑定模型、工具、动态检查及资源版本。私有 continuation、SDK、锁和连接不会随审批持久化。工具参数本身也不得放入密钥。外部写入和宿主存档无法通过框架自动形成跨系统事务。详见[恢复协议](../api/recovery.md)。

## 调度、计量与原生请求

独立输入用 `WorkerPool.map`。现有会话广播或收集用 `SessionGroup`，`on_result` 返回 `None` 表示接纳、`False` 拒绝、`True` 接纳且已经交付。失败和拒绝仍计量。自主委派用 `Team`。授权表省略时使用可用项，显式提供表后缺失的行不授权。

共享 `SharedBudget` 的 Token 上限生效时，模型请求需顺序结算，避免多次花费同一余额。委派应在工具中或两轮之间发起。`run.child` 默认从空白会话和空工具权限开始，只能借用明确允许的相同父绑定。等待子任务结束再退出父执行。重建子任务要关联相同父任务和正确账本。并发运行时间按活跃区间并集计算，不包括等待人工审批的空闲时间。已报告用量下界读 `reported_tokens`，精确值缺失时 `tokens` 或基于明细的价格可能为 `None`。

已有原生多模态历史时，给 `AgentRun` 传 [RunPlan](../api/host.md)，用 `await run.run()` 执行。一次 `complete(step)` 对应一轮，透传 `step.current`，返回后本轮权限即过期。`preflight` 同步完成校验，`execute` 异步返回 `ToolOutput`，`replay` 按完整配对结果更新原生消息。可以使用[官方回填函数](../api/inference.md)。单项中途拒绝只保留完成前缀，整局撤权抑制回填。`settled_tools` 只证明成功派发并完成回填的工具，不代表交付。任务依赖图调度另见[并发接口](../api/team.md)。

## 可运行的业务示例

[圆桌讨论](../../examples/roundtable.py)可以运行 `python examples/roundtable.py --once`。用 `--research 探索` 演示只把授权结果交给作者。[七人狼人杀](../../examples/werewolf.py)使用私密会话、动态投票范围和共享局预算，整局最多 120 轮推理，包含修正。每名玩家的私有请求都会发送给所配模型。下列命令会产生实际请求，使用可信的空白私有路径。

```bash
python examples/werewolf.py --live --seed 7 --save match.sqlite --pause-after 1
python examples/werewolf.py --live --seed 7 --resume match.sqlite
```

存档含明文裁判信息，请勿分发。恢复要匹配种子、模式和目标地址。旧局使用原版本收尾。已派发推理在调用前记账，中断时尚未提交的决定仍需续做。自动化的离线决策与故障注入均在 [tests/scenarios](../../tests/scenarios/)。

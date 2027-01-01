# 审批、检查点与恢复协议

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc10

需要审批、写入或中断恢复时，请保留 `session = agent.session(...)`。每次执行结束后先读 `session.recovery`。团队通过 `TeamSession.recovery` 找到待处理的成员，再读取成员会话。原生 `RunPlan` 的确认和恢复事务由宿主维护。

| `session.recovery` | 宿主下一步 |
| --- | --- |
| `busy` | 等待当前运行和成员预留释放 |
| `none` | 可提交新任务 |
| `resume` | 检查 `session.checkpoint.waiting`，仅按 `answer is None` 的等待项 ID 提交答复。普通暂停可直接 `await session.resume()` |
| `redeliver` | 按原 ID 重交标记项的原始外部结果，禁止重复执行操作 |
| `reconcile` | 用 `session.uncertain.id` 查询目标端，核实后调用 `session.reconcile` |
| `discard` | 检查点已被其他运行消费，或仅供对账的状态已核实。保存业务结论后用 `session.discard()` 释放本地引用，不影响新所有者 |
| `clear` | 撤权后 `epoch` 已失效且无待办。核实权限后用 `session.clear()` 开启新代次，或为新身份另建会话 |

动作由 [SessionState](../../src/yawn_agent/session.py#L182) 根据当前占用、检查点和代次计算。完成对账或放弃后再读一次。`resume` 仍需满足权限、剩余额度和绑定要求。

## Wait

[源码](../../src/yawn_agent/checkpoint.py#L123)

```text
Wait(kind: Literal['confirm', 'ask', 'external'], prompt: str, reference: str)
```

会话级 `review(invocation)` 返回 `Wait` 或 `None`。`prompt` 为向获授权操作人展示的提示。`reference` 是非空可信引用，须绑定审批身份、授权范围、具体资源及版本。无效类型或空引用抛出 `ValueError`。

| `kind` | 允许的答复 | 接受后的动作 |
| --- | --- | --- |
| `confirm` | `True` 或 `False` | 同意后重新核验并调用本地工具 |
| `ask` | 字符串或 `False` | 将答复作为工具结果，不调用本地工具 |
| `external` | 外部结果字符串或 `False` | 宿主提供已执行结果，框架复核权限和工具可用性，按需投影后回填 |

`False` 表示拒绝，回填拒绝结果。工具级 `confirm` 只能申请确认。若同时设置会话审查，其返回值必须为空或与工具级确认相同。审批逻辑必须可重复执行，不能修改规范化参数。

## Pending

[源码](../../src/yawn_agent/checkpoint.py#L136)

| 属性 | 类型 | 含义 |
| --- | --- | --- |
| `call` | `ToolCall` | 原始提案，恢复时比对 |
| `wait` | `Wait` | 原审查要求及资源引用 |
| `id` | `str` | 自动生成的等待项 ID，作为 `resume(answers)` 的键 |
| `answer` | `bool \| str \| None` | 尚未回答时为空，部分答复可随新检查点保存 |
| `redeliver` | `bool` | 仅关键字，默认 `False`。已收到外部结果但投影前再次中断，检查点只保留重交要求。按原 ID 提交原结果字符串，禁止改为拒绝或重新写入 |

### Pending.respond

```text
Pending.respond(value: str | bool) -> Pending
```

按等待类型校验答复并返回新对象，原实例保持不变。答复类型错误或同一项已答复时抛出 `ValueError`。应用通常直接向 `session.resume` 提交答复映射。

## WriteReceipt

[源码](../../src/yawn_agent/checkpoint.py#L165)

单项写入凭据。执行本地写入的工具应将 `ToolContext.operation_id` 传给目标端。外部交接的写入沿用 `Pending.id`。目标端应按这个 ID 查询和去重。`ToolCall.id` 仅配对模型消息。凭据不保存未经投影的工具返回正文。

| 属性 | 含义 |
| --- | --- |
| `id: str` | 目标端查询与本地对账使用的操作 ID |
| `call: ToolCall` | 原始提案。撤权后的脱敏凭据使用占位调用 |
| `index: int`、`number: int` | 原批次下标与任务内调用位置，分别从 0 和 1 开始。脱敏对账占位项可能无位置信息 |
| `step: int` | 最初提出该操作的推理序号 |
| `key: str`、`reference: str` | 规范化操作指纹和审查引用。用于识别同一任务较早轮次已成功的相同操作 |
| `status` | `success` 已确认完成，`not_executed` 已证明未执行，`unknown` 尚不能确定 |
| `dispatched: bool` | 该版本凭据生成时是否已记录派发。写前快照的假值不能证明崩溃后目标端没有执行 |

同一批次中两个不同位置可以具有完全相同的参数。跨独立任务也会生成新操作 ID。业务如需跨任务去重，应另设业务键并在目标端事务中校验。

## Checkpoint

[源码](../../src/yawn_agent/checkpoint.py#L226)

未决任务的一次性恢复状态。运行构造检查点，会话保存当前引用。请使用 `session.checkpoint` 获取最新版本。已被新运行领取的旧引用不能再次恢复或导出。以下为格式 3 的逻辑字段，持久化请使用 `dumps` 和 `load`。

| 字段 | 目的 |
| --- | --- |
| `id`、`scope`、`task_id`、`run_id` | 检查点版本、会话归属、原任务与创建此版本的运行 |
| `parent_id`、`shared_id` | 绑定父运行和共享账户。父运行依赖不能仅靠序列化子任务解除 |
| `budget`、`elapsed`、`rounds`、`calls` | 总约束与累计消费位置，恢复后不重置 |
| `reported_tokens` | `int`，默认 0。累计可核实的已报告量，恢复时直接承接 |
| `tokens`、`input_tokens`、`output_tokens`、`attempts` | 已结算的模型消费，缺失值保持未知 |
| `proposals`、`dispatched`、`reused`、`repairs` | 已提出、派发、复用及结构纠错次数 |
| `history`、`protected_from` | 已配对历史及保护边界。已生效但缺少投影的写入使用中性结果补齐 |
| `indices` | `tuple[int, ...]`，与 `operations` 一一对应的原批次下标。恢复后不从头编号 |
| `operations`、`waiting`、`seen` | 未执行的提案（含并行组中尚未拿到槽的项）、已答或未答等待项、已见模型调用 ID 集合 |
| `groups`、`selected`、`allowed` | 当次工具选择和授权上限 |
| `binding`、`guards`、`contract` | 待执行及受保护交换中所有工具的绑定标识、检查种类（含投影）、输出约束及临时上下文存在性 |
| `writes`、`reconciliation_only` | 有序写入凭据及是否只允许对账 |

已经关闭可选组的历史读工具仍需在定义及授权中，待办与写入工具须保持可用。绑定校验只比较可表达的结构。检查函数的实现、校验谓词引用的数据库版本、动态上下文内容和真实身份必须由宿主复核。工具重新注册时应提供稳定版本标识，改变实现或授权范围时更新版本。未声明版本的绑定带 `local:`，保存会话或导出检查点会列出相关工具并告警。重建时绑定不匹配会指明工具名，不能通过改写摘要跳过复核。

答复由 [AgentSession.resume](core.md#agentsessionresume) 在领取时合并。可部分答复，标记为 `redeliver` 的结果必须重新提交原文。恢复先校验归属、工具和输出约束、总上限与答复，再同步消费本地版本。已领取的任务沿用 `task_id`、操作凭据和累计计量，每次恢复使用新的 `run_id`。

### 团队成员手工恢复

从 [TeamSession.recovery](team.md#teamsessionrecovery) 取得待处理成员后，通过 `await thread[name].resume(answers)` 接续该成员自己的任务。检查点仍核对原 `ask_team` 工具绑定。原委派预留已释放，手工执行没有该席位的委派权。后缀中尚未执行的 `ask_team` 按原位置回填拒绝，不向其他成员发消息，后续模型请求也隐藏该工具。待成员均处理完毕，再用 `thread.run(...)` 发起下一次协作。

### Checkpoint.resolved

rc9 已移除该公开方法。请用 [SessionState.reconcile](core.md#sessionstatereconcile) 核实写入并更新检查点。示例中 `lookup_operation` 由宿主实现，按操作 ID 查询目标端。

```python
receipt = session.uncertain
if receipt is not None:
    outcome = await lookup_operation(receipt.id)
    session.reconcile(receipt.id, outcome=outcome)
```

`success` 或 `not_executed` 会消费旧版本、更新凭据及对应的受保护工具结果，并将新检查点装回会话。`unknown` 保留原状态，继续阻止恢复、清空和放弃。宿主应在核实后保存最新检查点及业务结论。

### Checkpoint.dumps

```text
Checkpoint.dumps(accept: Callable[[Checkpoint], bool]) -> str
```

先调用 `accept(checkpoint)` 检查内容是否允许进入指定存储，明确通过后返回 JSON 字符串。已消费或审查拒绝时抛出 `ValueError`。审查应覆盖历史、参数、等待答复和媒体引用。序列化不提供加密、过期或原子领取。

### Checkpoint.load

```text
Checkpoint.load(source: str, claim: Callable[[str, str], bool]) -> Checkpoint
```

类方法。仅接收可信的宿主记录。解析格式、计数、历史边界、调用关联与凭据后调用 `claim(scope, id)`。宿主必须原子核对当前归属和版本，成功领取后返回 `True`。旧格式在宿主领取前拒绝。会话与共享账户快照仍用各自的格式 1。解析错误、校验错误与存储异常均可能向上传播。成功加载后仍须通过运行绑定校验。

## 存储与接管顺序

1. 在稳定边界保存 [AgentSession](core.md#agentsession-1) 的 `session.snapshot()`。它包含正式历史和待办 ID。另存 `checkpoint.dumps(accept)`、共享账户和业务进度。存储记录不得脱离原作用域单独复用。带普通待办创建会话时就会核对归属，防止错误会话先行对账或放弃。已消费的旧引用不能再次导出会话快照。
2. 接管时验证宿主业务版本、权限与所有权，停止旧实例的写入资格。原子领取当前检查点，拒绝重放旧副本。
3. 每个 [共享账户](runtime.md#sharedbudgetrestore) 只恢复一次。使用 `agent.session(scope=..., snapshot=..., checkpoint=..., shared=...)` 重新绑定守卫及工具。原任务临时指定输出、上下文、工具范围或预算时，通过 `session.turn(...)` 重新提供相符设置，必要时还原 `activate(...)` 的选择，再 `await run.resume(...)`。
4. 若存在 `session.uncertain`，按操作 ID 查询目标。保存核实结果和新检查点后再继续。仅供对账的记录不能调用 `resume`。
5. 业务完成、放弃或撤权时，在宿主存储中封存结论并废止旧领取资格。平台送达单独记账。

### 同步保存与最终封存

`persist(checkpoint)` 必须同步提交并返回 `None`。请在回调中序列化传入的检查点。执行仍占用会话时，`session.snapshot()` 会拒绝导出。需要持久化的写入应在执行前绑定保存回调。

- 本地写入先保存意图，复核后派发，再保存操作凭据。外部写入按原等待项 ID 保存已确认的事实。
- 暂停或等待审批时先保存待办，保存后复核权限。设有 `Budget.seconds` 时会把首次保存和复核耗时计入 `elapsed`，在交出执行权前补存。待发审批会在补存后再次核对时限、授权与工具选择。仅更新时间可能保留同一 `Checkpoint.id`，存储端须接受同一持有者对该版本的更新。
- 保存期间发生纠偏，已同意且尚未执行的本地操作将换用新等待项 ID，请求重新确认。已接收的外部结果仍需按原 ID 处理。
- 已写入后发生输出校验失败等情况，清理阶段会保存最新可恢复状态，包含已付出的推理成本。未知写入、仅对账记录以及刚刚失败的持久化不在清理阶段自动重存。
- 最终补存失败会发出 `persist_failed` 并传播异常。原本的 `paused` 或 `waiting` 结果会改为 `failed`。请核对存储中的当前版本与本地 `session.checkpoint`，暂停对外分发审批。

实现见 [等待与复核](../../src/yawn_agent/agent.py#L717)、[封存](../../src/yawn_agent/session.py#L128) 和 [退出补存](../../src/yawn_agent/agent.py#L1149)。

## 写入故障处理

| 中断位置 | 可用事实 | 恢复要求 |
| --- | --- | --- |
| 写前 `persist` 异常 | 本地凭据为 `not_executed` 且 `dispatched=False`，存储提交状态可能不明 | 核验持久记录与所有者，不能假定数据库已回滚 |
| 已写入意图，未保存最终结果 | 旧记录可能仍是 `unknown` 且 `dispatched=False` | 查询目标端，禁止依据旧快照直接重发 |
| 写入中取消、超时或断线 | 可能已经产生外部副作用 | 核实后调用 `reconcile`。无法核实时保持阻塞 |
| 成功后投影、序列化或持久化失败 | 本地凭据可能成功，旧持久副本仍为未知 | 复核目标并保存结论。仅缺最终回答时可考虑 `inference_only=True` |
| 写入中清空或撤权 | 仅保留最少的操作标识、状态和计量，清除历史、参数及授权 | 核实后保存结果并放弃待办，禁止接续原私密上下文 |

若写入结果已核实且只缺最终回答，可用 `await session.resume(inference_only=True)` 禁用工具并请求收尾。此模式不接受答复。有未执行后缀时，必须已有写入凭据且没有待处理的 `external` 项。使用前确认可以放弃剩余本地提案。需要核实平台送达时，保留 `run = session.turn(...)`，改用 `await run.resume(inference_only=True)`，实际送达后再调用 `await run.mark_delivered(result)`。

### 共享额度的恢复边界

共享账本必须覆盖该任务已发起的推理、实际派发和仍保留的外部交接。若共享 token 总量已知，还会对照本任务的已知用量。账本明显落后时拒绝接管。因拒绝和复用也会占用本地调用位置，不能直接比较两边的 `calls`。这些条件只能发现矛盾，无法凭一个任务反推出整组消耗。宿主仍须在同一事务中保存账本、会话、待办和业务版本。

## 验证依据

[封存与接管](../../tests/test_lifecycle_boundaries.py) · [恢复再中断](../../tests/test_resume_interruptions.py) · [恢复测试](../../tests/test_recovery.py) · [领取与交接](../../tests/test_claims.py) · [文件整理及持久化实例](../../tests/scenarios/organize.py)

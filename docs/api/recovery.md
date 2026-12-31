# 审批、检查点与恢复协议

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc6

标准会话由宿主控制存储和所有权。运行负责生成可接管的数据、检查绑定、保留已消费额度与写入事实。原生 `RunPlan` 的确认与恢复事务由宿主独立维护。

## Wait

[源码](../../src/yawn_agent/checkpoint.py#L90)

```text
Wait(kind: Literal['confirm', 'ask', 'external'], prompt: str, reference: str)
```

会话级 `review(invocation)` 返回 `Wait` 或 `None`。`prompt` 为向获授权操作人展示的提示。`reference` 是非空可信引用，须绑定审批身份、授权范围、具体资源及版本。无效类型或空引用抛出 `ValueError`。

| `kind` | 允许的答复 | 接受后的动作 |
| --- | --- | --- |
| `confirm` | `True` 或 `False` | 同意后重新核验并调用本地工具 |
| `ask` | 字符串或 `False` | 将答复作为工具结果，不调用本地工具 |
| `external` | 外部结果字符串或 `False` | 宿主提供已执行结果，框架按序回填。配置投影时先投影 |

`False` 表示拒绝，回填拒绝结果。工具级 `confirm` 只能申请确认。若同时设置会话审查，其返回值必须为空或与工具级确认相同。审批逻辑必须可重复执行，不能修改规范化参数。

## Pending

[源码](../../src/yawn_agent/checkpoint.py#L103)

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

[源码](../../src/yawn_agent/checkpoint.py#L125)

单项外部操作凭据。标准本地写入通过 `ToolContext.operation_id` 把 `id` 传给目标。带写入标志的外部交接在接受结果时沿用对应等待项 ID。凭据不保存未经投影的工具返回正文。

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

[源码](../../src/yawn_agent/checkpoint.py#L186)

未决任务的一次性恢复状态。使用 `session.checkpoint` 获取，由运行构造。以下为格式 3 的逻辑字段分组，持久化请使用 `dumps` 和 `load`。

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

已经关闭可选组的历史读工具仍需在定义及授权中，待办与写入工具须保持可用。绑定校验只比较可表达的结构。检查函数的实现、校验谓词引用的数据库版本、动态上下文内容和真实身份必须由宿主复核。工具重新注册时应提供稳定版本标识，改变实现或授权范围时更新版本。

### Checkpoint.respond

```text
Checkpoint.respond(answers: Mapping[str, bool | str]) -> tuple[Pending, ...]
```

按等待项 ID 合并答复并返回新的 `Pending` 元组。支持部分答复，已消费版本、遗漏必须重交的原结果、未知 ID、已回答项或类型错误会抛出 `ValueError`。该方法不派发工具。

### Checkpoint.resolved

```text
Checkpoint.resolved(outcome: Literal['success', 'not_executed']) -> Checkpoint
```

仅当最后一项写入状态为 `unknown` 时有效。以已核实结论替换凭据和受保护历史中对应的工具结果，消费旧版本，生成新 ID。常规应用应使用 `session.reconcile`，由会话同步更新当前引用。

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

1. 保存 `session.snapshot()` 的正式历史及待办 ID，另存 `checkpoint.dumps(accept)`、共享账户与业务进度。存储记录不得脱离原作用域单独复用。
2. 接管时验证宿主业务版本、权限与所有权，停止旧实例的写入资格。原子领取当前检查点，拒绝重放旧副本。
3. 每个共享账户只恢复一次。使用 `agent.session(scope=..., snapshot=..., checkpoint=..., shared=...)` 重新绑定守卫及工具。恢复额外输出配置时使用 `session.turn(...).resume(...)`。
4. 若存在 `session.uncertain`，按操作 ID 查询目标。保存核实结果和新检查点后再继续。仅供对账的记录不能调用 `resume`。
5. 业务完成、放弃或撤权时，在宿主存储中封存结论并废止旧领取资格。平台送达单独记账。

## 写入故障处理

| 中断位置 | 可用事实 | 恢复要求 |
| --- | --- | --- |
| 写前 `persist` 异常 | 本地凭据为 `not_executed` 且 `dispatched=False`，存储提交状态可能不明 | 核验持久记录与所有者，不能假定数据库已回滚 |
| 已写入意图，未保存最终结果 | 旧记录可能仍是 `unknown` 且 `dispatched=False` | 查询目标端，禁止依据旧快照直接重发 |
| 写入中取消、超时或断线 | 可能已经产生外部副作用 | 核实后调用 `reconcile`。无法核实时保持阻塞 |
| 成功后投影、序列化或持久化失败 | 本地凭据可能成功，旧持久副本仍为未知 | 复核目标并保存结论。仅缺最终回答时可考虑 `inference_only=True` |
| 写入中清空或撤权 | 仅保留最少的操作标识、状态和计量，清除历史、参数及授权 | 核实后保存结果并放弃待办，禁止接续原私密上下文 |

## 验证依据

[恢复再中断](../../tests/test_resume_interruptions.py) · [恢复测试](../../tests/test_recovery.py) · [领取与交接](../../tests/test_claims.py) · [文件整理及持久化实例](../../examples/organize.py)

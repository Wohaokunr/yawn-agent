# 运行条件、资源计量与事件

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc10

`Budget` 定义上限。一次执行的 `AgentResult` 记录同一逻辑任务截至本次结束的累计消耗。多个会话一起花费的额度由同一个 `SharedBudget` 实例管理。审批恢复沿用已发生的费用，按 `task_id` 汇总时取最新结果即可。

## Budget

[源码](../../src/yawn_agent/budget.py#L73)

```text
Budget(
    rounds: int = 8,
    seconds: float | None = None,
    tokens: int | None = None,
    batch: ToolLimits = ToolLimits(),
    tool_calls: int | None = None,
    max_output_tokens: int | None = None,
    model_seconds: float | None = None,
)
```

预算在构造后冻结。任一侧的批次调用数为零时，标准模型请求不提供工具。非法额度在构造时抛出 `ValueError`。

| 字段 | 单位和约束 |
| --- | --- |
| `rounds` | 模型推理轮数，正整数。标准运行最后一轮不再提供工具 |
| `seconds` | 任务活跃秒数，有限正数。等待审批的空闲间隔不计入 |
| `model_seconds` | 单次请求的有限正数秒。排队结束后起算，包含最终授权、输入估算和端口内部重试 |
| `tokens` | 累计 token 总量，正整数。缺少总用量时不能继续受限推理 |
| `max_output_tokens` | 单次请求输出上限，正整数。独立于输入实际成本 |
| `tool_calls` | 本任务工具调用额度，非负整数。零表示无普通工具额度 |
| `batch` | 单批调用数、单条参数长度和安全读取并行度 |

### Budget.tightened

```text
Budget.tightened(original: Budget) -> Budget
```

逐维取当前规则与原上限的较小值，返回新的 `Budget`。可选字段为 `None` 时表示该侧没有附加上限。默认字段也参与比较。在 `rounds=20` 的定义上传 `Budget(tokens=100)`，本次轮次上限会收紧到默认 8。只调整一维可用 `dataclasses.replace(agent.budget, tokens=100)`。执行时还须满足共享账户的上限。

### Budget.remaining

```text
Budget.remaining(
    *,
    rounds: int,
    tool_calls: int,
    seconds: float,
    tokens: int | None = 0,
    original: Budget | None = None,
) -> tuple[Budget, Budget | None]
```

用于宿主已保存累计量的任务。先按 `original` 收紧总上限，再减去已使用的轮次、工具位置、时间和 token。返回 `(有效总上限, 可用预算)`。累计数必须非负，时间须有限，否则抛出 `ValueError`。

- 时间耗尽抛出 `asyncio.TimeoutError`。轮次耗尽、有限额且用量未知或余额不足时，第二项为 `None`。
- 工具余额最低为零，仍可保留纯文本收尾机会。未知用量应显式传 `tokens=None`。
- 标准检查点在恢复时自行还原累计量，传入的是总上限。将已扣减的余额再次作为总上限会重复扣减。

### Budget.load

```text
Budget.load(data: dict[str, Any]) -> Budget
```

从可信快照重建预算并验证各项上限。

## ToolLimits

[源码](../../src/yawn_agent/tools.py#L308)

```text
ToolLimits(calls: int = 16, arguments: int = 65536, parallel: int = 4)
```

`calls` 为单批最大提案数，`arguments` 为每条原始参数串的字符上限，二者须为非负整数。`parallel` 为相邻安全读的最大并行数，须为正整数。非法值抛出 `ValueError`。

## SharedBudget

[源码](../../src/yawn_agent/budget.py#L330)

```text
SharedBudget(limit: Budget)
```

同一事件循环内的共享账户。创建时传入共同上限 `limit`，账户生成唯一 `id`。把同一实例传给相关会话的 `shared`，或读取 `TeamSession.shared`。配置共享 token 上限时，模型请求串行进入计量区间。各自准备上下文和执行工具仍可并行。

| 账户字段 | 记账时点 |
| --- | --- |
| `rounds`、`attempts` | 实际进入模型端口前认领一轮。端口可重试多次，退出时按报告的传输尝试次数结算 |
| `tokens`、`input_tokens`、`output_tokens` | 总量、输入、输出分别累加。任一项缺报后，该项累计值保持 `None` |
| `reported_tokens` | 已知总量加上缺报请求明确报告的部分，作为累计下界。不能据此推断剩余额度 |
| `calls` | 本地派发前认领，外部任务在首次交接时认领。等待同一份外部结果和恢复回填不重复认领 |
| `elapsed` | 所有活跃区间的并集秒数。最后一个执行离开时结算，重叠区间只计一次 |

只读属性 `remaining_calls` 和 `remaining_tokens` 返回剩余额度，未设置对应上限时返回 `None`。有 token 上限且用量未知时余额属性返回 0，诊断应一并查看 `tokens`。

### SharedBudget.snapshot

```text
SharedBudget.snapshot() -> dict[str, Any]
```

返回格式 1 的 JSON 兼容账本。有在途模型请求时，快照中的 `tokens`、`input_tokens`、`output_tokens` 和 `attempts` 均为 `None`，仍保留已结算的 `reported_tokens`、认领轮次和工具额度。设置 `seconds` 且仍有活跃执行时抛出 `RuntimeError`。应用应在可恢复的事务边界一起保存账本与任务进度。

### SharedBudget.restore

```text
SharedBudget.restore(data: dict[str, Any], *, limit: Budget) -> SharedBudget
```

类方法。校验持久记录，保留原账户标识和累计消耗，在原上限与传入 `limit` 中取较严者。旧账本缺少的输入、输出和尝试次数仍为未知。若旧账本仅记录总量，已知总量也作为已报告下界。非法计数或格式会拒绝恢复。同一账户只恢复一次，再将该实例传给各关联会话。

**运行时计量方法**

下列方法用于执行循环。标准会话已自动调用，宿主再次手工调用会造成重复计量。额度耗尽可能抛出包内控制异常 `Exhausted`，标准运行入口会将其转换为结果原因。

### SharedBudget.active

```text
SharedBudget.active() -> ContextManager[float | None]
```

同步上下文管理器，进入和退出时维护活跃运行数，提供剩余秒数或 `None`。

### SharedBudget.check

```text
SharedBudget.check(*, more: bool = True, needs_round: bool = False) -> int | None
```

检查总量、可选的下一轮和时间条件，返回 token 余额或 `None`。`more=False` 允许恰好用完时结束。

### SharedBudget.offer

```text
SharedBudget.offer(step: AgentRound, *, preview: bool) -> AgentRound
```

返回附加共享约束的 `AgentRound`，尚未计费。准备上下文之前和实际请求之前分别计算一次，后一次反映排队期间其他成员的消耗。

### SharedBudget.begin

```text
SharedBudget.begin() -> None
```

再次检查并增加推理及在途计数。

### SharedBudget.settle

```text
SharedBudget.settle(message: Reply | ModelError | None) -> None
```

减少在途计数，累计 `Reply` 或 `ModelError` 报告的用量，无法核实则保留未知。模型端口抛错或迟到的回复仍需结算。标准执行在 [推理退出时](../../src/yawn_agent/agent.py#L622) 同步更新任务与共享账户。

### SharedBudget.claim

```text
SharedBudget.claim(count: int, *, final: bool = False) -> None
```

检查并增加共享工具消耗。普通工具还要求后续推理轮次可用。

### SharedBudget.admission

```text
SharedBudget.admission(limit: Budget) -> tuple[asyncio.Lock | None, float | None]
```

返回请求需要取得的计量锁与有效模型时限。只有设置共享 Token 上限时才串行计量。锁覆盖排队后的授权、复核余额、估算、请求及用量结算，动态上下文准备与工具执行在锁外。最后一个活跃执行结束且锁已释放时丢弃旧锁，保留累计用量。

## AgentRound

[源码](../../src/yawn_agent/engine.py#L40)

```text
AgentRound(
    index: int,
    final: bool,
    stopped_early: bool,
    remaining_tokens: int | None = None,
    remaining_calls: int | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    current: Callable[[], Awaitable[bool]] | None = None,
    max_output_tokens: int | None = None,
    settled_tools: frozenset[str] = frozenset(),
    forget_reads: Callable[[set[str]], None] | None = None,
)
```

单轮条件快照。`index` 从 0 开始，`final` 表示进入收尾阶段，`stopped_early` 表示由提前停止工具的条件触发。`remaining_tokens`、`remaining_calls`、`max_output_tokens` 是当前可用量，排队后还可能收紧。

`on_text` 和 `current` 用于增量输出及授权。`settled_tools` 是原生计划此前成功派发并回填的工具名称。`forget_reads` 通知已压缩的工具调用 ID，避免复用已离开上下文的证据。回调仅在本次请求内有效。

## AgentResult

[源码](../../src/yawn_agent/engine.py#L80)

冻结的单次执行结果，泛型参数为结构化值类型。恢复后计量字段包含同一任务此前的消耗。多次执行结果不能直接相加。

| 属性 | 类型 | 契约 |
| --- | --- | --- |
| `text` | `str` | 可见正文。受保护结果可能为空 |
| `value` | `T \| None` | 通过结构和业务校验的输出对象 |
| `reason`、`phase` | `str` | 结束原因、生成结果时的运行阶段，见[状态表](../architecture/lifecycle.md) |
| `committed` | `bool` | 对应会话增量是否已接受，不能证明外部投递 |
| `completed` | `bool` | 只读。仅当 `reason == "stop"` 为真。业务接纳和平台送达另行确认 |
| `run_id` | `str` | 本次执行 ID，默认空字符串。不同恢复运行的 ID 不同 |
| `reported_tokens` | `int` | 默认 0。总量完整时等于 `tokens`。有缺报时仅累计明确上报的部分，不能推断免费或可用余额 |
| `repairs` | `int` | 默认 0。逻辑任务累计使用的结构纠错次数 |
| `issue` | `tuple[str, str] \| None` | 默认 `None`。`invalid_output` 的字段路径及规则码，隐藏决定时清除。不得在规则中嵌入私密内容 |
| `task_id` | `str` | 首次取得会话执行权时生成，恢复沿用。排队阶段结束的成员可能为空 |
| `rounds`、`attempts` | `int`、`int \| None` | 模型端口调用轮次及端口报告的传输尝试次数 |
| `tokens`、`input_tokens`、`output_tokens` | `int \| None` | 三个独立累计值。未知量不按零折算，超额保留真实数值 |
| `elapsed` | `float` | 本任务已记录的累计活跃秒数 |
| `proposals`、`calls` | `int` | 模型返回的提案总数、任务内已记账的调用位置数。审批拒绝、复用和外部结果按序结算时也占用位置 |
| `dispatched`、`reused` | `int` | 实际派发次数、读复用或已完成写入复用次数。写前快照经目标核实为已执行时可补记派发 |
| `planned`、`checks` | `tuple[ToolCall, ...]`、`tuple[CallCheck, ...]` | 预览提案与静态检查结果 |
| `waiting`、`writes` | `tuple[Pending, ...]`、`tuple[WriteReceipt, ...]` | 未答复的等待项与可见写入凭据。失败或撤权时凭据可能只存在于会话检查点 |
| `exhausted` | `bool` | 只读属性，仅当 `reason == "budget"` 为真 |

### AgentResult.require

```text
AgentResult.require() -> T
```

仅在 `reason == "stop"` 且 `value` 非空时返回已校验对象。否则抛出 `ModelError`，原因为实际结束原因或 `missing_output`。

### AgentResult.cost

```text
AgentResult.cost(input_rate: float, output_rate: float) -> float | None
```

按输入和输出的每 token 单价计算 `input_tokens × input_rate + output_tokens × output_rate`。缺任一分项时返回 `None`。调用方负责币种及单价换算。

## Event

[源码](../../src/yawn_agent/events.py#L25)

冻结的运行事件。`on_event` 同步接收生命周期元数据，`AgentRun.stream` 还能接收临时正文。`run.events` 只保留选定事件，达到 256 条后先删除最早 64 条。手工构造 `Event` 时，`status` 之后的字段和所有计量字段都用关键字传入。

| 属性 | 含义 |
| --- | --- |
| `kind`、`step`、`phase`、`status` | 事件名、从零开始的步骤、当前阶段、事件相关状态 |
| `task_id`、`run_id`、`parent_id` | 任务、本次运行、父运行的标识 |
| `team_id`、`member`、`target` | 团队会话 ID、当前成员、协作对象。独立执行为空。按 `team_id` 关联一次委派及后续多次运行，`parent_id` 关联直接请求者 |
| `call_id`、`tool` | 可选提案 ID 与工具名称。按不可信外部输入处理 |
| `rounds`、`attempts`、`tokens`、`input_tokens`、`output_tokens`、`reported_tokens` | 执行事件发生时的累计模型用量。口径与 `AgentResult` 相同 |
| `calls`、`proposals`、`dispatched`、`reused`、`repairs` | 任务内的调用位置、提案、派发、复用、结构纠错累计值 |
| `text` | 流式正文片段。正式发布以最终结果为准 |
| `completed`、`total`、`cancellable` | 工具进度和是否支持中断的提示 |
| `timings` | 结束事件的阶段耗时元组，按本次执行的阶段累加，单位为秒。使用 `perf_counter`，不含先前执行 |

| 事件类别 | `kind` |
| --- | --- |
| [团队协作](team.md#teamsessionrun) | `request`、`response`、`team_end`。末项的 `step` 是团队累计轮数 |
| 执行边界 | `start`、`resumed`、`waiting`、`paused`、`cancelled`、`revoked`、`failed`、`persist_failed`、`end` |
| 推理与上下文 | `context`、`compressed`、`model`、`model_done`、`budget`、`text` |
| 工具交互 | `proposed`、`validated`、`invalid`、`denied`、`permission`、`planned`、`tool`、`progress`、`tool_done`、`reused` |

`model` 可能先于排队和最终授权，`tool` 可能先于派发前复核。以 `end` 或运行结果读取任务累计量。`text`、`request`、`response` 不携带计量。`team_end` 仅汇总共享账户的轮次、尝试次数、token 各项和 `calls`，成员各自的提案、派发、复用和纠错数须查看成员事件。

观察回调的普通异常被隔离，持久化使用 `persist`。清理期间的补存异常产生 `persist_failed`，之后仍尝试发出 `end`。

[事件流](../../src/yawn_agent/agent.py#L233) 对前 32 个常规事件提供缓冲，缓冲满后慢消费者会阻塞发布。取消、失败和结束等有限的收尾通知可继续入队，以免父任务和消费者相互等待。取出 `text` 和 `progress` 时再次检查可见权限。撤权、代次变化或取消后，队列中尚未交付的正文和进度会被过滤。提前退出上下文会停止未完成的执行，继续排空队列并等待生产者完成异步清理。

## Receipt

[源码](../../src/yawn_agent/events.py#L74)

```text
Receipt(run_id: str)
```

`id` 是输入标识，`run_id` 是目标运行，`status` 表示处理状态，`delivered` 是宿主确认的最终结果送达标记。回执只在进程内维护。

| `steer` 输入类型 | 处理 |
| --- | --- |
| `note`、`member` | 追加用户信息或带标识的同伴资料，不主动中断当前提案 |
| `correct` | 纠正方向，阻止尚未派发的过时提案 |
| `pause` | 在可暂停位置保存待办 |
| `cancel`、`revoke` | 请求中断，撤权还会使私密上下文失效 |

文本不得为空白，单次最多 16384 字符，积压达到 32 项时拒绝更多文本。重复的同类控制请求复用现有回执。控制优先级依次为撤权、取消、暂停。在执行自身回调中提出的取消可由外部调用者继续触发中断。已中断的工作只等待清理。原生 `RunPlan` 仅接收 `cancel` 和 `revoke`。

### Receipt.wait

```text
async Receipt.wait() -> str
```

异步等待处理终态。文本从 `pending` 到 `in_context`，收到可处理模型回复后为 `processed`。控制请求生效也记为 `processed`。已进入可恢复上下文、尚未获得可处理回复时为 `checkpointed`，接续该检查点无需再投递正文。其余未消费输入为 `unconsumed`，由宿主按消息 ID 核实是否重投。此方法不等待外部送达。业务消息持久化和重投由宿主处理。

## 验证依据

[预算](../../tests/test_budget.py) · [流式输出](../../tests/test_stream.py) · [运行控制](../../tests/test_control.py) · [重复中断与清理](../../tests/test_intervention_cleanup.py)

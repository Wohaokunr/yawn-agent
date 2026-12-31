# 运行条件、资源计量与事件

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc7

本页区分执行前的预算约束、运行期间的累计计量和返回给调用方的结果记录。模型请求次数、传输尝试次数、工具提案数与实际派发数分别统计。

## Budget

[源码](../../src/yawn_agent/budget.py#L72)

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

冻结的完整资源上限定义。单项收紧可用 `dataclasses.replace(agent.budget, tokens=500)`。本地或共享批次调用数为零时，标准请求不提供工具。默认值适用于新任务，恢复任务继续使用已发生的累计消耗。非法额度在构造时抛出 `ValueError`。

| 字段 | 单位和约束 |
| --- | --- |
| `rounds` | 模型推理轮数，正整数。标准运行最后一轮不再提供工具 |
| `seconds` | 任务活跃秒数，有限正数。等待审批的空闲间隔不计入 |
| `model_seconds` | 单次模型调用的时限，有限正数。取得共享模型锁后开始计算，覆盖该次端口内部重试 |
| `tokens` | 累计 token 总量，正整数。缺少总用量时不能继续受限推理 |
| `max_output_tokens` | 单次请求输出上限，正整数。独立于输入实际成本 |
| `tool_calls` | 本任务工具调用额度，非负整数。零表示无普通工具额度 |
| `batch` | 单批调用数、单条参数长度和安全读取并行度 |

### Budget.tightened

```text
Budget.tightened(original: Budget) -> Budget
```

逐维取当前规则与原上限的较小值，返回新的 `Budget`。可选字段为 `None` 时表示该侧没有附加上限。显式构造的预算对象的默认字段也参与比较。例如在 `rounds=20` 的定义上传 `Budget(tokens=100)`，本次轮次上限会收紧到默认 8。需要只调整一维时用 `dataclasses.replace(agent.budget, tokens=100)`。当次执行还会与会话及共享账户原有限制相交。不会通过猜测参数是否显式提供来扩大授权。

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

```text
Budget.load(data: dict[str, Any]) -> Budget
```

从可信快照重建预算并验证各项上限。

## ToolLimits

[源码](../../src/yawn_agent/tools.py#L295)

```text
ToolLimits(calls: int = 16, arguments: int = 65536, parallel: int = 4)
```

`calls` 为单批最大提案数，`arguments` 为每条原始参数串的字符上限，二者须为非负整数。`parallel` 为相邻安全读的最大并行数，须为正整数。非法值抛出 `ValueError`。

## SharedBudget

[源码](../../src/yawn_agent/budget.py#L323)

```text
SharedBudget(limit: Budget)
```

同一事件循环内的共享账户。`limit` 为共同上限，`id` 为账户标识，`rounds`、`calls`、`tokens`、`elapsed` 分别记录累计推理轮数、认领的工具次数、总 token 和活跃时间。运行中累计计时按活跃区间并集结算。限制总 token 时，共享模型请求串行进入计量区间，避免并发使用同一份余额。

只读属性 `remaining_calls` 和 `remaining_tokens` 返回剩余额度，未设置对应上限时返回 `None`。有 token 上限且用量未知时余额属性返回 0，诊断应一并查看 `tokens`。

### SharedBudget.snapshot

```text
SharedBudget.snapshot() -> dict[str, Any]
```

返回 JSON 兼容账本。存在在途模型调用时，快照总量记为 `None`。有总时限且运行仍活跃时抛出 `RuntimeError`。应用应在可恢复的事务边界保存账本与任务进度。

### SharedBudget.restore

```text
SharedBudget.restore(data: dict[str, Any], *, limit: Budget) -> SharedBudget
```

类方法。校验持久记录，保留原账户标识和累计消耗，在原上限与传入 `limit` 中取较严者。非法计数或格式会拒绝恢复。同一账户只恢复一次，再将该实例传给各关联会话。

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

返回附加共享约束的 `AgentRound`，尚未计费。

### SharedBudget.begin

```text
SharedBudget.begin() -> None
```

再次检查并增加推理及在途计数。

### SharedBudget.settle

```text
SharedBudget.settle(message: Reply | ModelError | None) -> None
```

减少在途计数，累计 `Reply` 或 `ModelError` 报告的用量，无法核实则保留未知。

### SharedBudget.claim

```text
SharedBudget.claim(count: int, *, final: bool = False) -> None
```

检查并增加共享工具消耗。普通工具还要求后续推理轮次可用。

```text
SharedBudget.admission(limit: Budget) -> tuple[asyncio.Lock | None, float | None]
```

返回请求需要取得的计量锁与有效模型时限。只有设置共享 token 上限时才串行计量。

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
| `task_id` | `str` | 关联同一任务的多次执行。未入场的团队任务可能为空 |
| `rounds`、`attempts` | `int`、`int \| None` | 模型端口调用轮次及端口报告的传输尝试次数 |
| `tokens`、`input_tokens`、`output_tokens` | `int \| None` | 三个独立累计值。未知量不按零折算，超额保留真实数值 |
| `elapsed` | `float` | 本任务已记录的累计活跃秒数 |
| `proposals`、`calls` | `int` | 模型提案数、累计记账的工具调用数。静态拒绝和动态处理的计数时点不同 |
| `dispatched`、`reused` | `int` | 实际进入工具执行的次数、读复用或已完成写入复用次数 |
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

[源码](../../src/yawn_agent/events.py#L23)

冻结的运行事件。`on_event` 同步接收生命周期元数据，`AgentRun.stream` 还能接收临时正文。`run.events` 只保留选定事件，达到 256 条后先删除最早 64 条。

| 属性 | 含义 |
| --- | --- |
| `kind`、`step`、`phase`、`status` | 事件名、从零开始的步骤、当前阶段、事件相关状态 |
| `task_id`、`run_id`、`parent_id` | 任务、本次运行、父运行的标识 |
| `team_id`、`member`、`target` | 团队会话 ID、当前成员、协作对象。独立执行为空。按 `team_id` 关联一次委派及后续多次运行，`parent_id` 关联直接请求者 |
| `call_id`、`tool` | 可选提案 ID 与工具名称。按不可信外部输入处理 |
| `tokens`、`attempts`、`calls`、`proposals`、`dispatched`、`reused` | 事件发生时的计量快照。部分事件没有总量数据 |
| `text` | 流式正文片段。正式发布以最终结果为准 |
| `completed`、`total`、`cancellable` | 工具进度和是否支持中断的提示 |
| `timings` | 结束事件的阶段耗时元组，按本次执行的阶段累加，单位为秒。使用 `perf_counter`，不含先前执行 |

| 事件类别 | `kind` |
| --- | --- |
| [团队协作](team.md#teamsessionrun) | `request`、`response`、`team_end`。末项的 `step` 是团队累计轮数，`calls` 和 `tokens` 也是团队累计值 |
| 执行边界 | `start`、`resumed`、`waiting`、`paused`、`cancelled`、`revoked`、`failed`、`persist_failed`、`end` |
| 推理与上下文 | `context`、`compressed`、`model`、`model_done`、`budget`、`text` |
| 工具交互 | `proposed`、`validated`、`invalid`、`denied`、`permission`、`planned`、`tool`、`progress`、`tool_done`、`reused` |

`model` 可能先于排队和最终授权，`tool` 可能先于派发前复核。实际计量应读取结果。清理期间的补存异常产生 `persist_failed`，之后仍尝试发出 `end`。同步观察回调的普通异常被隔离，不能用观察者承担持久化。流队列容量为 32。慢消费者会对生产任务施加背压，提前退出上下文将触发取消和清理。

## Receipt

[源码](../../src/yawn_agent/events.py#L68)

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

文本不得为空白，单次最多 16384 字符，积压达到 32 项时拒绝更多文本。重复的同类控制请求复用现有回执。控制优先级依次为撤权、取消、暂停。

### Receipt.wait

```text
async Receipt.wait() -> str
```

异步等待处理终态。文本从 `pending` 到 `in_context`，收到可处理模型回复后为 `processed`。控制请求生效也记为 `processed`。已进入可恢复上下文、尚未获得可处理回复时为 `checkpointed`，接续该检查点无需再投递正文。其余未消费输入为 `unconsumed`，由宿主按消息 ID 核实是否重投。此方法不等待外部送达。业务消息持久化和重投由宿主处理。

## 验证依据

[预算](../../tests/test_budget.py) · [流式输出](../../tests/test_stream.py) · [运行控制](../../tests/test_control.py)

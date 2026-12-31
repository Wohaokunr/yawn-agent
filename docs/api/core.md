# 核心 API · 定义、会话与运行

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc7

本页定义标准会话的创建、调用、恢复与结果访问契约。所有公开名称均从 `yawn_agent` 导入。`T` 为定义的默认输出类型，`U` 为单次运行指定的输出类型。

## Agent

[源码](../../src/yawn_agent/definition.py#L30)

```text
Agent(
    model: Model | None = None,
    tools: Sequence[Tool] = (),
    budget: Budget = Budget(),
    instructions: str = '',
    window: ContextWindow | None = None,
    estimate_input: Callable[[ModelRequest], int] | None = None,
    context: Callable[[AgentRound], Awaitable[tuple[Message, ...]]] | None = None,
    project: Callable[[Invocation, ToolOutput], str | Awaitable[str]] | None = None,
    output: Structured[T] | type[T] | None = None,
    *, name: str = '', description: str = '', peers: Sequence[str] | None = None,
)
```

可复用的执行定义。构造时固定工具序列、生成默认工具目录和指令前缀。重名工具抛出 `ValueError`。不同身份可共享无私有会话状态的定义。

| 参数及同名属性 | 语义 |
| --- | --- |
| `model` | 实现异步 [Model](model.md#model) 协议。缺省继承团队模型。单独运行或创建会话时必须已配置。由应用管理连接生命周期 |
| `name` | 成员在团队内唯一的名称，不能有首尾空白。独立运行时可省略 |
| `description` | 可公开给获准联系本成员的队友的能力说明。不会自动复制 `instructions` |
| `peers` | 可主动联系的成员名序列。省略时允许同队其他成员，空序列禁止主动委派。授权有方向，不能指定自己。详见[团队](team.md#team) |
| `tools` | 有序工具集合。未指定分组的工具默认启用，仍受会话和运行允许名单限制 |
| `budget` | 新任务默认上限，参见[预算](runtime.md#budget) |
| `instructions` | 非空时构造固定系统消息，置于模型请求前缀 |
| `window` | [ContextWindow](context.md#contextwindow) 实例。缺省发送完整历史 |
| `estimate_input` | 同步估算输入 token。存在总 token 余额时调用，须返回非负整数，否则抛 `ValueError` |
| `context` | 每轮异步获取附加消息。接收当轮条件，返回消息元组 |
| `project` | 接收规范化调用和工具结果，返回文本或产生文本的可等待对象。支持本地与外部结果。异步等待后重新检查授权。投影失败不撤销已成功的写入 |
| `output` | 可信 dataclass 类型或 `Structured`。指定类型时自动构造对应约束 |

### Agent.run

```text
async Agent.run(message: Message | str) -> AgentResult[T]
```

在新会话执行一次独立任务，不继承之前的历史。使用带写入或确认的工具时需保留 `chat = agent.session()` 并调用 `await chat.run(message)`，以便处理取消后的检查点。一次性入口遇到写工具会在执行前抛出 `ValueError`。

### Agent.session

```text
Agent.session(
    *,
    scope: str = '',
    allowed_tools: frozenset[str] | None = None,
    active_groups: frozenset[str] = frozenset(),
    current: Callable[[], Awaitable[bool]] | None = None,
    permit: Callable[[ToolCall], Awaitable[bool]] | None = None,
    review: Callable[[Invocation], Wait | None] | None = None,
    shared: SharedBudget | None = None,
    persist: Callable[[Checkpoint], None] | None = None,
    on_event: Callable[[Event], None] | None = None,
    history_chars: int | None = None,
    checkpoint: Checkpoint | None = None,
    snapshot: dict[str, Any] | None = None,
) -> AgentSession[T]
```

创建绑定到当前定义的独立会话。返回值持有后续运行所需的配置，调用方无需逐次传递会话级检查函数。

| 参数 | 约束及效果 |
| --- | --- |
| `scope` | 稳定的会话归属标识。导出会话快照时必须非空。宿主负责身份认证 |
| `allowed_tools` | 最大允许工具名集合。`None` 表示不额外约束，空集禁用全部工具 |
| `active_groups` | 初始启用的可选工具组 |
| `current` | 异步会话授权检查，必须明确返回 `True` 才通过 |
| `permit` | 异步单项工具许可检查，参数是原始 `ToolCall`。可能重复执行 |
| `review` | 同步审查 `Invocation`，返回 `Wait` 或 `None`。不得修改参数或执行真实操作 |
| `shared` | 共享预算实例。关联任务必须复用相同对象 |
| `persist` | 同步保存 `Checkpoint`。成功提交返回 `None`，失败抛出异常 |
| `on_event` | 同步观察生命周期元数据。异常可能被抑制，禁止依赖它提交业务事务 |
| `history_chars` | 已提交会话的字符留存上限。要求正整数，省略时不限 |
| `checkpoint` | 待接管任务，必须匹配权限、作用域、工具和任务配置 |
| `snapshot` | 已提交会话的可信记录。与检查点 ID、共享账户、归属或守卫不匹配时抛出 `ValueError` |

## AgentSession

[源码](../../src/yawn_agent/session.py#L34)

```text
AgentSession(
    messages: list[Message] = [],
    *,
    retain_continuations: bool = False,
    checkpoint: Checkpoint | None = None,
    history_chars: int | None = None,
)
```

保存单一对话的正式历史。通常由 `Agent.session()` 创建。直接构造只提供独立状态容器，需显式交给 `AgentRun(agent, session)`。未绑定的会话调用 `turn` 会抛出 `ValueError`。

| 属性 | 读写规则 |
| --- | --- |
| `messages` | 已提交的 `Message` 列表。仅在空闲且没有待办时人工调整，保持工具提案与结果配对 |
| `retain_continuations` | 默认提交时移除供应商私有续接状态。仅适合可信、隔离的内存会话显式保留 |
| `checkpoint` | 当前待办或 `None`。运行接管时会消费原对象 |
| `history_chars` | 会话留存上限，按完整轮次淘汰 |
| `uncertain` | 只读 `WriteReceipt \| None`，指向需要核实的最后一次未知写入 |

### AgentSession.recovery

只读属性，类型为 `Literal["busy", "none", "resume", "redeliver", "reconcile", "discard"]`。按当前会话事实计算，读取不执行回调、不领取任务、不授予权限，不能据此断言可以安全重试。

| 值 | 含义及后续操作 |
| --- | --- |
| `busy` | 正在执行、被团队预留或有未裁决草稿。等待当前所有者退出 |
| `none` | 无本地检查点。另查宿主的持久记录、写入和交付 |
| `resume` | 有可尝试接管的状态。核实授权和余额，仅提交未答项。没有新答复时可以调用 `await session.resume()` |
| `redeliver` | 必须用原 `Pending.id` 重交已完成的外部结果，禁止重新执行操作 |
| `reconcile` | 按 `uncertain.id` 向目标核实，调用 `reconcile` 后重新读取本属性 |
| `discard` | 撤权后的凭据只供存档与放弃，不得继续推理 |

### AgentSession.turn

```text
AgentSession.turn(
    *, output: Structured[U] | type[U] | None = None,
    context: Sequence[Message] = (), budget: Budget | None = None,
    allowed_tools: frozenset[str] | None = None,
) -> AgentRun[U]  # 未指定 output 时为 AgentRun[T]
```

创建一次可寻址的运行，尚未取得会话独占权。通过此方法收窄工具集合。直接改写运行字段可能造成目录与授权不符，获取独占权时目录越权会抛出 `ValueError`。`output` 替换本次输出约束，`context` 在每次请求中附加到定义级动态上下文之后。`budget` 和 `allowed_tools` 仅可收紧已有授权。恢复时须重新传入所需的临时上下文和动态约束。

### AgentSession.run

```text
async AgentSession.run(
    message: Message | str | None = None, *,
    output: Structured[U] | type[U] | None = None,
    context: Sequence[Message] = (), budget: Budget | None = None,
    allowed_tools: frozenset[str] | None = None,
) -> AgentResult[U]  # 未指定 output 时为 AgentResult[T]
```

创建并执行一次运行，等价于 `await session.turn(...).run(message)`。字符串转为用户消息，`Message` 保留原角色，`None` 不追加新输入。额外参数为 `turn` 的关键字参数，错误和副作用见 `AgentRun.run`。

### AgentSession.resume

```text
async AgentSession.resume(
    answers: dict[str, bool | str] | None = None,
    *,
    inference_only: bool = False,
) -> AgentResult[T]
```

使用会话默认配置创建新运行，调用其 `resume`。需要重绑本次任务的额外配置时使用 `session.turn(...).resume(...)`。成功接管后沿用原任务标识和累计消耗。一次恢复消耗一个版本。无论返回或抛出，都应重读本会话的 `recovery` 与 `checkpoint`。

### AgentSession.snapshot

```text
AgentSession.snapshot() -> dict[str, Any]
```

导出独立的可序列化会话记录。运行中、团队草稿待决或已撤权时抛出 `RuntimeError`。未绑定或 `scope` 为空时抛出 `ValueError`。检查点正文和共享账本需要另行保存。

### AgentSession.reconcile

```text
AgentSession.reconcile(
    operation_id: str,
    *,
    outcome: Literal['success', 'not_executed', 'unknown'],
) -> None
```

根据目标端证据核实当前未知写入。`operation_id` 必须为 `session.uncertain.id`。`success` 和 `not_executed` 生成核实后的新检查点，`unknown` 保持阻塞。活跃运行、缺少相应凭据或 ID 不匹配时抛出 `ValueError`。不直接调用目标端，不自动保存新检查点。

### AgentSession.discard

```text
AgentSession.discard() -> None
```

消费并移除待办，保留既有历史。存在活跃运行、未决团队草稿或未核实写入时抛出 `RuntimeError`。不会作废已导出的存储副本。

### AgentSession.clear

```text
AgentSession.clear() -> None
```

清空历史，使先前创建的运行失效并尝试中断当前执行。已有未知写入时抛出 `RuntimeError`。若清空发生在写入执行期间，运行结束后仍可能产生仅供对账的检查点。此方法为同步调用，调用方仍须等待在途任务退出。

### 会话与调度器的协作契约

`binding` 为创建时的授权绑定。`epoch` 是当前身份标记，撤销后不可用。以下操作供调度器使用。应用发送通知、收集和接纳结果时优先通过 Team，保持同批资格复核和事务顺序。

```text
AgentSession.validate(run: AgentRun) -> object | None
```

校验运行的静态授权，返回身份标记。

```text
AgentSession.owns(run: AgentRun) -> bool
```

判断是否为当前独占运行。

```text
AgentSession.available_to(run: AgentRun) -> bool
```

检查是否允许该运行发起子任务。

```text
AgentSession.reserved(kind: type[D]) -> D | None
```

按类型取得当前预留，缺失或类型不匹配时返回 None。

```text
AgentSession.check_notice(text: str) -> None
```

检查当前收件状态和输入限制，不写入历史。

```text
AgentSession.tell(message: Message) -> Receipt | None
```

在整组通过检查后投递。运行中的收件人返回回执，空闲者直接提交。

```text
AgentSession.accept(key: U, result: AgentResult[T], notify: Callable[[U, AgentResult[T]], bool | None] | None = None) -> AgentResult[T]
```

在有效预留内接纳候选。同步回调拒绝或抛错时回滚候选增量。

## AgentRun

[源码](../../src/yawn_agent/agent.py#L55)

```text
AgentRun(
    agent: Agent[T] | RunPlan,
    session: AgentSession = AgentSession(),
    permit: Callable[[ToolCall], Awaitable[bool]] | None = None,
    allowed_tools: frozenset[str] | None = None,
    current: Callable[[], Awaitable[bool]] | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    stop_tools: Callable[[], bool] | None = None,
    regenerate: Callable[[str], bool] | None = None,
    reads: ReadCache | None = None,
    on_event: Callable[[Event], None] | None = None,
    *,
    active_groups: InitVar[frozenset[str]] = frozenset(),
    dry_run: bool = False,
    shared: InitVar[SharedBudget | None] = None,
    persist: Callable[[Checkpoint], None] | None = None,
    review: Callable[[Invocation], Wait | None] | None = None,
    scope: str = '',
)
```

一次性执行对象。`InitVar` 表示构造输入。若需查询共享账户请保留宿主原引用；`usage` 由执行器管理，业务读取返回结果上的累计字段。`agent` 可为标准定义或 [RunPlan](host.md#runplan)。对已绑定的 `session`，框架检查定义、共享账户、原有检查回调和工具授权。推荐通过 `session.turn` 取得绑定正确的对象。

| 参数或属性 | 契约 |
| --- | --- |
| `scope`、`current`、`permit`、`review`、`persist`、`shared`、`on_event`、`active_groups`、`allowed_tools` | 继承会话配置。直接构造时不得移除已绑定的守卫或扩大工具授权 |
| `on_text` | 异步增量文本回调。结构化输出和预览运行关闭该通道 |
| `stop_tools` | 同步检查是否应停止派发并进入收尾 |
| `regenerate` | 非最终轮收到正常文本后调用。返回真值时重新请求，继续消耗原预算 |
| `reads` | 运行内的重复读策略，参见 [ReadCache](tools.md#readcache) |
| `dry_run` | 发起真实推理并进行静态预检，跳过工具派发、动态工具许可、审批、回填和正式历史提交 |
| `task_id: str`、`run_id: str` | 任务和本次执行标识。恢复沿用原任务 ID，每次执行产生新运行 ID |
| `result: AgentResult[T] \| None` | 运行结束后可用。已取得执行权的异常路径也可能保留失败现场 |
| `events: list[Event]` | 有界的部分事件记录。完整订阅用 `on_event` 或 `stream` |
| `calls: int`、`settled_tools: frozenset[str]` | 只读累计调用位置、原生计划中成功派发并完成回填的工具名称 |

### AgentRun.run

```text
async AgentRun.run(message: Message | str | None = None) -> AgentResult[T]
```

获取会话独占权，推进模型和工具循环，返回 [AgentResult](runtime.md#agentresult)。同一对象只能执行一次。标准会话仅在成功接受最终回答后提交本次增量。原生计划自行提供输入，不能额外传消息或非空会话历史。

- `RuntimeError` 表示重复运行、会话忙、存在未接管待办或未核实写入。
- `ValueError` 表示绑定、归属、会话代次或输入方式冲突。
- 外部取消、模型异常、总时限与宿主回调异常可能向上传播。调用方须保留运行对象以检查 `result` 和会话凭据。正常结束原因见[运行结果](runtime.md#agentresult)。

### AgentRun.resume

```text
async AgentRun.resume(
    answers: dict[str, bool | str] | None = None,
    *,
    inference_only: bool = False,
) -> AgentResult[T]
```

`answers` 按 `Pending.id` 提供布尔确认或字符串答复，可部分提交。`inference_only=True` 禁用本次工具派发，适用于只剩模型总结的已核实任务，可能舍弃未执行的本地后缀。仍有外部结果待回填时不能使用该模式。

`inference_only=True` 不能同时提交非空答复。已回答项不可覆盖。承接中再次中断以当时未结算操作和已收到的答复生成后继版本。写操作可能已经完成，禁止直接重用旧副本。

检查点已消费、仅供对账、绑定不符、扩大额度或答复不合法时抛出 `ValueError`。已用时间达到收紧后的上限时抛出 `asyncio.TimeoutError`。约束详见[恢复协议](recovery.md)。

### AgentRun.discover

```text
AgentRun.discover(
    group: str | None = None,
    *,
    query: str = '',
    limit: int | None = None,
) -> tuple[ToolSpec, ...]
```

按组和关键词返回可发现的工具元数据，不改变授权。关键词匹配名称和说明，最长 128 字符。含关键词且未给上限时最多返回 10 项，显式 `limit` 范围为 1 至 200，越界抛出 `ValueError`。原生计划返回空元组。

### AgentRun.activate

```text
AgentRun.activate(*groups: str, names: tuple[str, ...] = ()) -> None
```

替换可选工具组和显式选择的名称，保留允许范围内的默认工具，按注册顺序重建目录并清空读缓存。影响后续请求，不能扩大会话授权。原生计划调用抛出 `TypeError`。

### AgentRun.child

```text
AgentRun.child(
    agent: Agent[U],
    *,
    allowed_tools: set[str] | frozenset[str] = frozenset(),
    checkpoint: Checkpoint | None = None,
) -> AgentRun[U]
```

从共享账户创建空会话子运行。默认无工具。授权名称必须绑定父运行当前持有的同一工具实例。父运行关闭、无共享账户、预览、原生计划、扩大授权或持久父任务直接委派写工具都会触发 `ValueError`。恢复子运行要求原父运行仍有效。

### AgentRun.stream

```text
AgentRun.stream(
    message: Message | str | None = None,
    *,
    answers: dict[str, bool | str] | None = None,
    inference_only: bool = False,
) -> AsyncContextManager[AsyncIterator[Event]]
```

用 `async with` 打开流，异步迭代 [Event](runtime.md#event)。指定 `answers` 或 `inference_only` 时走恢复路径，不允许同时提供新消息。提前离开上下文会取消并等待生产任务。完整消费后从 `run.result` 读取最终结果。流中正文和进度在出队时核实可见性。若同时配置 `on_text`，队列满引起的等待结束后也要重新授权。已交付的片段无法收回。

### AgentRun.steer

```text
AgentRun.steer(
    text: str = '', *,
    kind: Literal['note', 'correct', 'member', 'pause', 'cancel', 'revoke'] = 'note',
    scope: str = '',
) -> Receipt
```

向当前活跃且归属匹配的运行提交干预，返回 [Receipt](runtime.md#receipt)。输入不合法、身份不符、运行未开始或已经结束时抛出 `ValueError`。积压或正文超限抛出 `asyncio.QueueFull`。原生计划仅接受 `cancel` 与 `revoke`。

### AgentRun.mark_delivered

```text
async AgentRun.mark_delivered(result: AgentResult) -> None
```

外部渠道确认最终回答已送达后，将该运行中已处理的输入回执标为送达。检查运行已结束、结果对象身份、`stop`、当前授权和会话代次。不匹配时抛出 `ValueError`。不调用外部渠道。

## 验证依据

[会话快照](../../tests/test_session_snapshot.py) · [运行与绑定](../../tests/test_runs.py) · [权限与提交](../../tests/test_guards.py) · [工具选择](../../tests/test_selection.py)

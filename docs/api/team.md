# 团队协作、并发与任务调度

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc10

| 谁决定下一项工作 | 使用方式 | 调用方保留什么 |
| --- | --- | --- |
| 调用方已有彼此独立的输入 | [`await pool.map(work, items)`](#workerpoolmap) | 需要共享并发上限时保留 `WorkerPool` |
| 宿主指定成员、问题和接纳规则 | [`await group.collect(prompts)`](#sessiongroupcollect) | `SessionGroup` 和各自的会话 |
| 负责人根据目标自主委派 | [`await team.run(message)`](#teamrun) | 可复用 `Team`。追问、写入或恢复时保留 [`TeamSession`](#teamsession-1) |
| 宿主从业务任务表动态认领 | [`await run_team(claim, work, settle, current=...)`](#run_team) | 依赖、作业归属和提交记录 |

## Team

[源码](../../src/yawn_agent/team.py#L48) · [成员与授权](../../src/yawn_agent/collaboration.py#L35)

```text
Team(
    members: Sequence[Agent], *,
    leader: Agent[T],
    model: Model | Route | None = None,
    peers: Mapping[str, Collection[str]] | None = None,
    allowed_tools: Mapping[str, Collection[str]] | None = None,
    budget: Budget | None = None,
    pool: WorkerPool | None = None,
)
```

`Team[T]` 定义成员、委派方向和工具上限。`leader` 必须是 `members` 中的同一个 [Agent](core.md#agent) 对象，其输出类型决定 `T`。其他成员可使用各自的输出类型。每位成员优先使用自己的模型，缺省时使用团队 `model`。

```python
from yawn_agent import Agent, Team, WorkerPool

lead = Agent(name="负责人")
reviewer = Agent(name="评审", description="检查结论与依据是否一致")
team = Team(
    [lead, reviewer],
    leader=lead,
    model=model,
    peers={"负责人": ["评审"]},
    pool=WorkerPool(lambda: (1, 1)),
)
thread = team.session()
result = await thread.run("给出结论并请评审核对依据")
```

`peers` 与 `allowed_tools` 分别控制联系对象和业务工具。键为成员名，值为名称集合。上例只允许负责人主动请求评审，评审仍能回复。

| 参数 | 省略或传 `None` | 显式映射 |
| --- | --- | --- |
| `peers` | 每人都能联系其他成员 | 每人只能向列出的成员发起请求 |
| `allowed_tools` | 保留各自注册的业务工具 | 每人只保留列出的本人工具，仍受工具组和运行限制 |

显式映射中缺少的成员按空集合处理。`peers={}` 关闭全部主动委派。`allowed_tools={}` 关闭全部业务工具，协作工具 `ask_team` 由 `peers` 单独控制。构造时固定授权，之后修改输入映射不影响已有团队。同一份 `Agent` 可同时用于权限不同的团队。

名称须非空、唯一且无首尾空白。缺少模型、未知成员、向自己授权、未知业务工具、业务工具占用 `ask_team` 名称都会引发 `ValueError`。将单个字符串或字节串用作名称集合会引发 `TypeError`。

每个团队会话共用一份 `budget`，默认 `Budget(rounds=32, tool_calls=64, seconds=120)`。传入自定义预算将整体替换默认值。成员每项任务还受自身 `Agent.budget` 限制。一次 `ask_team` 占一个工具调用名额，接收者的模型请求、业务工具和后续修复另计。`pool` 可在多个会话间共享。

### Team.run

```text
async Team.run(
    message: str, *, check: Callable[[AgentResult[T]], str | None] | None = None,
    on_event: Callable[[Event], None] | None = None,
) -> AgentResult[T]
```

每次创建独立会话，返回负责人结果。并发调用各有自己的历史和共享账本。只要授权后的成员工具中含写工具，就在执行前抛出 `ValueError`。这时应保留 `team.session()`，以便处理审批和写入对账。回调和结束原因见 [TeamSession.run](#teamsessionrun)。

### Team.session

```text
Team.session() -> TeamSession[T]
```

为每位成员创建独立会话。`Team.run`、`TeamSession.run` 及嵌套委派在一次任务内共享同配置 Route 的连接。成员自带的模型优先。借用的模型客户端、工具及其闭包仍由宿主管理。涉及外部私有数据时，由宿主隔离各身份可访问的资料并在真实操作前复核权限。

## TeamSession

[源码](../../src/yawn_agent/team.py#L357)

```text
TeamSession(team: Team[T])
```

使用 [`thread = team.session()`](#teamsession) 创建。`TeamSession[T]` 负责一个目标及后续追问。`thread.shared` 是这段协作唯一的 [SharedBudget](runtime.md#sharedbudget)。受信任的宿主可用 `thread[name]` 取得成员的 [AgentSession](core.md#agentsession-1)，查看该成员的私有历史、检查点和待办。后续目标沿用这些历史和共享账本。

### TeamSession.run

```text
async TeamSession.run(
    message: str, *, check: Callable[[AgentResult[T]], str | None] | None = None,
    on_event: Callable[[Event], None] | None = None,
) -> AgentResult[T]
```

同一会话一次运行一个目标。`thread.recovery` 非空时抛出 `RuntimeError`。负责人和获准委派的成员可在各自任务中调用 `ask_team`。可见的接收者信息限于获准的名称和公开 `description`。独立调用 `thread[name].run(...)` 或接管成员待办时，模型目录中不提供团队委派工具。

```json
{"tasks":[{"to":"成本","task":"估算工时"},{"to":"体验","task":"复核取舍"}]}
```

每批每人最多接收一项非空任务。不同接收者可并行处理，各自只收到对应的 `task`。所有接收者都成功且提交后，调用者得到按姓名索引的 JSON 对象，值为各人的最终文本，结构化文本也以字符串传递。再次请求同一成员会沿用其会话。独立的多次 `ask_team` 按工具顺序执行，结果也经过调用者配置的 `project`。

框架不会自动转发系统指令、完整私聊、工具目录或凭据。模型可能复述已见内容，宿主应先投影敏感工具输出，再约束可交付字段。收到请求不会扩大成员权限。

- 等待子任务时，发送者保留会话独占权并归还并发名额。子任务继承截止时刻。发送者重新取得名额并复核双方身份后才接收回复。单槽池也能处理嵌套委派。
- `check` 同步接收通过结构校验的负责人候选结果。返回 `None` 接受，返回非空原因字符串则撤回负责人本轮历史并给出 `blocked`。其他返回值引发 `TypeError`。已完成的成员任务、实际写入与用量仍然有效。
- `on_event` 同步接收 [Event](runtime.md#event)。`request` 标明 `new`、`follow_up`、`cycle` 或 `busy`，`response` 携带成员结束原因。`end` 表示一次成员执行结束，`team_end` 带团队共享账户的累计计量。返回的 `AgentResult[T]` 只计负责人本项任务的消耗。

| 结果 | 含义及处理 |
| --- | --- |
| `stop` 且 `committed` 为真 | 读 `text` 或 `require()`。正式交付仍由宿主完成 |
| `blocked` | 业务验收未通过。`text` 是阻碍原因，`value` 为空 |
| `tool_failed` | 本次指派存在未解决的工具失败。只有同名工具、相同归一化参数的后续成功才消除此项失败 |
| `invalid_calls`、`invalid_output` | 检查授权范围、参数、接收者和输出约束 |
| `cycle`、`busy` | 请求指向等待链上的祖先，或目标已被占用、存在待办 |
| `queue_full`、`budget`、`timeout`、`unavailable`、`revoked` | 检查并发容量、预算、模型和权限。依赖未完成时停止转交 |
| `waiting`、`unknown` 等 | 逐一处理 [成员待办](#teamsessionrecovery)。负责人结果可能没有成员的等待项 |
| 外部取消或未分类异常 | 等待子任务清理后向调用方传播。检查实际写入和未决任务 |

### TeamSession.recovery

`thread.recovery` 是即时生成的 `dict[str, str]`，只列出需要等待或处理的成员。以对应的 `seat = thread[name]` 为准，每步处理后重新读取。空字典表示可以提交新目标。

| 值 | 下一步 |
| --- | --- |
| `busy` | 等待当前执行或预留结束 |
| `resume` | 查看 `seat.checkpoint.waiting`，按待办 ID 提交答复，再用 `await seat.resume(answers)` 接管 |
| `redeliver` | 重新提供已完成的外部结果，避免重复执行 |
| `reconcile` | 按 `seat.uncertain.id` 在目标系统核验，调用 `seat.reconcile(operation_id, outcome=...)` |
| `discard` | 核对并保存必要证据后用 `seat.discard()` 清除不可继续的版本 |
| `clear` | 旧会话已失权。宿主重新核验归属后才可用 `seat.clear()` 开始新一代 |

恢复只继续该成员的任务。已结束的上层等待链不会自动重建。宿主核对结果后再决定如何追问。需跨进程接管时，显式保存宿主事务、会话快照、共享账户和[检查点](recovery.md)。

## SessionGroup

[源码](../../src/yawn_agent/team.py#L87)

```text
SessionGroup(sessions: Mapping[K, AgentSession], *, pool: WorkerPool | None = None)
```

### 显式会话映射

`SessionGroup[K]` 接收宿主已经创建的会话。`K` 是可哈希的席位键。`group[key]` 返回对应会话，`iter(group)` 按当前映射顺序遍历键。组内保留会话本身的授权、历史与账本。同一批 `collect` 只复用配置相同的连接资源，批次结束时自动关闭自建客户端。共享计量时，应将同一个 `SharedBudget` 实例传给各会话。

```python
from yawn_agent import SessionGroup

group = SessionGroup({"甲": agent.session(scope="a"), "乙": agent.session(scope="b")})
results = await group.collect(
    {"甲": "检查格式", "乙": "检查数值"},
    on_result=lambda key, result: None if result.completed and key == "甲" else False,
)
```

上例只接纳甲的成功回合，尚未确认外部送达。具体约定见[提交协议](#提交协议)。

传入未绑定的状态会引发 `TypeError`。重复使用同一会话、同一共享账户 ID 对应多个实例会引发 `ValueError`。传入 `pool` 可限制同时执行的成员数。省略时由宿主控制批量规模。

### SessionGroup.join

```text
SessionGroup.join(name: K, session: AgentSession) -> None
```

绑定空闲会话。重复名称、活跃执行、已撤权或存在未决预留时抛出 `ValueError`。新成员不会自动获得既往广播或其他成员历史。

### SessionGroup.leave

```text
SessionGroup.leave(name: K) -> None
```

移除成员并立即使原会话代次和预留失效，再中断该席位排队、执行或复核中的工作。同名重入，即使复用原会话对象，也不能领取旧请求或旧结果。若同一会话还用于其他组，失效同样作用于该会话。不存在的名称抛出 `KeyError`。

同步返回时，异步清理可能仍在继续。宿主应保留原会话引用，等待正在运行的操作结束，按 `recovery` 处理已发生的写入和核对义务。

### SessionGroup.tell

```text
async SessionGroup.tell(text: str, *, to: Iterable[K] | None = None) -> dict[K, Receipt]
```

`to=None` 表示当前全体成员。定向发送使用 `to=[name]`，直接传入字符串或字节串会引发 `TypeError`。发送前逐一验证访问权，并复核全部收件人的席位代次、待办及输入容量。

- 空闲会话直接提交一条用户消息。单条通知超过任一空闲收件人的 `history_chars` 时抛出 `ValueError`。活跃执行接收 `note`，返回字典只包含这些执行的[回执](runtime.md#receipt)。
- 待审批、未决草稿或成员离开可能引发 `RuntimeError`。权限失效、输入队列已满分别可引发 `ModelError`、`asyncio.QueueFull`。
- 回执表示进程内处理状态。业务消息 ID、重复投递与消费游标由宿主维护。

### SessionGroup.collect

```text
async SessionGroup.collect(
    prompts: Mapping[K, str],
    *,
    output: Structured[T] | type[T] | Callable[[K], Structured[T]] | None = None,
    context: Callable[[K], Sequence[Message]] | None = None,
    timeout: float | None = None,
    on_result: Callable[[K, AgentResult[T]], bool | None] | None = None,
) -> dict[K, AgentResult[T]]
```

按输入键顺序返回各自的结果。入队前一次预留所选会话，直到收集结束。直接执行或其他组不能越过同一会话的预留。成员已被占用或存在检查点时抛出 `RuntimeError`。

| 参数 | 契约 |
| --- | --- |
| `prompts` | 每个成员独立的任务文本 |
| `output` | 统一的结构化约束、结果类或按键返回 `Structured` 的同步函数 |
| `context` | 按成员生成本次获准访问的消息序列，不直接追加到历史 |
| `timeout` | 第一段覆盖排队、执行和回调前复核。汇总复核共享第二段等长时限。同步事务和取消清理可能延长实际等待 |
| `on_result` | 每项完成后调用的同步函数。完成顺序可能不同于输入顺序，回调也可能收到失败结果 |

### 提交协议

未提供回调时，候选增量暂存在预留中，汇总时通过最终复核才提交。提供回调时，框架先复核当前席位，再临时追加成功回合。回调能读取包含本轮内容的席位快照，传入的结果尚未标记为已提交。

| 成功回答的回调结果 | 会话行为 |
| --- | --- |
| `None` | 接受本轮，尚未确认外部送达 |
| `True` | 接受本轮，并确认已实际交付 |
| `False` | 拒绝并恢复此前历史，包括被本次追加淘汰的消息，返回 `rejected` |
| 异常 | 撤销该席位的临时追加并向上传播。其他席位已完成的宿主事务仍然有效 |

失败结果不产生可接纳的回合。回调返回协程或其他类型会引发 `TypeError`。宿主应在同步事务内复核资料版本、成员归属和业务决定 ID。拒绝结果无法撤销模型费用或已执行的工具。

### 部分失败

`timeout`、`unavailable`、`queue_full`、`revoked` 和 `rejected` 等结果可能隐藏正文、结构值、等待项及写凭据，同时保留已知用量。回调前超时的候选尚未被接受。已接受后汇总复核失败，`committed` 仍可能为真。收集收到父任务取消、席位抛出的意外异常或接纳回调异常时，会立即中断其他席位并等待清理。即使守卫在取消后仍返回 `True`，也不会凭这次许可再派发工具或接纳候选。已经派发的外部操作仍须核对，此前已接受的决定仍有效，调用方可能拿不到完整返回字典。重启前以业务记录判断哪些决定已经生效。

### SessionGroup.snapshot

```text
SessionGroup.snapshot(*, only: Iterable[K] | None = None) -> dict[K, dict[str, Any]]
```

默认导出全部成员，也可在提交回调内用 `only=[name]` 导出本席位。直接传入字符串或字节串会引发 `TypeError`。未决草稿不能作为已完成的决定导出。会话须有非空 `scope`，并满足 [AgentSession.snapshot](core.md#agentsessionsnapshot) 的要求。共享账户和待办检查点另存。

## WorkerPool

[源码](../../src/yawn_agent/concurrency.py#L149)

```text
WorkerPool(limits: Callable[[], tuple[int, int]], *, max_waiting: int | None = None)
```

同一个事件循环内可共享容量池。`limits()` 返回总并发和每键并发，均须为正整数。每次入场时读取限制。释放名额时若仍有等待者，也会重读限制。缩小上限不会中断既有运行。`max_waiting` 限制等待名额的任务数量，零表示只允许立即入场，省略时不另设等待上限。配置不合法时抛出 `ValueError`。

### WorkerPool.map

```text
async WorkerPool.map(work: Callable[[V], Awaitable[T]], items: Mapping[K, V]) -> dict[K, T]
```

```python
from yawn_agent import WorkerPool

pool = WorkerPool(lambda: (4, 1))
answers = await pool.map(agent.run, {"a": "总结第一段", "b": "总结第二段"})
```

按映射取出输入值调用 `await work(value)`，键用于限流和关联结果。返回字典保持输入键顺序。启动时的总并发限制本批工作者数量，每项入场还须取得与 `slot(key)` 共用的名额。

普通返回值原样保留，包括表示业务失败的结果。工作抛出异常、入场遇到 `asyncio.QueueFull` 或调用方取消时，停止领取新项并等待其他工作清理，再向上传播。需要逐项处理模型失败和接纳历史时，使用 [SessionGroup.collect](#sessiongroupcollect)。

### WorkerPool.slot

```text
WorkerPool.slot(key: Hashable) -> AsyncContextManager[None]
```

异步上下文管理器，同时认领全局和单键名额。按等待顺序放行有资格的键，已饱和键不会阻塞其他可用键。只有确实需要排队且等待容量不足时抛出 `asyncio.QueueFull`。退出或取消时释放占用。等待用户或子任务前应先交还名额。

## ready_tasks

[源码](../../src/yawn_agent/concurrency.py#L247)

```text
ready_tasks(
    dependencies: Mapping[str, Iterable[str]],
    *,
    completed: AbstractSet[str] = frozenset(),
    active: AbstractSet[str] = frozenset(),
) -> list[str]
```

验证依赖关系，按声明顺序返回全部前置任务已完成且不在 `active` 或 `completed` 的作业名。未知依赖引发 `ValueError`，环引发 `graphlib.CycleError`。此函数只计算可认领的任务。

## run_team

[源码](../../src/yawn_agent/concurrency.py#L266)

```text
async run_team(
    claim: Callable[[], tuple[list[K], bool]],
    work: Callable[[K], Coroutine[Any, Any, T]],
    settle: Callable[[list[T]], bool],
    *,
    current: Callable[[], Awaitable[bool]],
) -> bool
```

`claim()` 同步返回新认领键列表及业务完成标志，`work(key)` 为单项协程。任一成员完成时复核 `current`，将已成功的结果交给同步 `settle`。当次同时存在失败时，先尝试结算成功项，再传播失败。重复认领活跃键抛出 `ValueError`。

业务报告完成且没有活跃或新工作时返回 `True`。授权失效、结算拒绝或无法继续推进时可返回 `False`。退出时取消并等待剩余任务。宿主负责原子认领、幂等提交与并发上限。

## cancel_and_join

[源码](../../src/yawn_agent/concurrency.py#L33)

```text
async cancel_and_join(
    tasks: Iterable[asyncio.Future[Any]],
    *,
    pending: Iterable[asyncio.Future[Any]] = (),
) -> None
```

对 `tasks` 发出取消，连同已经在停止的 `pending` 一起等待。不会对 `pending` 再次请求取消。清理期间收到的父级取消会在等待结束后继续传播。子任务返回值与异常不作为本函数的返回值。

## run_blocking

[源码](../../src/yawn_agent/tools.py#L159)

```text
async run_blocking(function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T
```

通过线程执行同步函数并返回其结果。外层取消时保留线程占用，待同步工作真正结束后再传播取消。线程无法由该方法强制终止，底层 I/O 需另设时限。

## 验证依据

[自主协作](../../tests/test_collaboration.py) · [成员生命周期和调度](../../tests/test_team.py) · [成员归属](../../tests/test_team_ownership.py) · [任务图](../../tests/test_team_review.py)

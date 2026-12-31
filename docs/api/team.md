# 团队协作、并发与任务调度

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc7

`Team(members=..., leader=...)` 让成员自主协作。已有会话和明确发言顺序时可用 `Team(sessions)`。两者都通过 `collect` 和同一个 `AgentRun` 执行。`WorkerPool` 控制运行容量。已有任务表和业务依赖的宿主可单独使用 `ready_tasks` 与 `run_team`。本页的 `K` 表示可哈希的成员或作业键。

## Team

[源码](../../src/yawn_agent/team.py#L203)

```text
Team(
    sessions: Mapping[K, AgentSession] | None = None, *,
    members: Sequence[Agent] | None = None, leader: Agent | None = None,
    model: Model | None = None, budget: Budget | None = None,
    pool: WorkerPool | None = None,
)
```

传入 `members` 时，`leader` 必须是列表中的同一个 [Agent](core.md#agent) 对象。所有成员均需命名，不能重名。成员自己的模型优先，缺省使用团队 `model`。两者都没有、同名工具占用 `ask_team`、协作范围包含未知成员或自己时抛出 `ValueError`。模型和业务工具由应用持有，团队不会关闭借入的连接。

`budget` 是整个目标的共享上限，默认 `Budget(rounds=32, tool_calls=64, seconds=120)`。每次发起成员任务还受自己的 `Agent.budget` 限制。每次 `ask_team` 计一次工具调用，被委派成员的推理和业务工具另计。重试、返工及结构化修复也消耗预算。提供自定义 `Budget` 会替换团队默认值，需要总时限时请显式传入 `seconds`。可复用同一个 `pool` 控制多个任务的并发。

### Team.run

```text
async Team.run(
    message: str, *, check: Callable[[AgentResult], str | None] | None = None,
    on_event: Callable[[Event], None] | None = None,
) -> AgentResult
```

提交一个新目标。每次创建独立的 [TeamSession](#teamsession-1)，并发调用不会共享对话或用量。返回负责人最终结果。参数和结束原因见 [TeamSession.run](#teamsessionrun)。涉及写工具时必须保留显式会话，否则本方法在执行前抛出 `ValueError`。旧式会话映射不支持此方法。

### Team.session

```text
Team.session() -> TeamSession
```

用团队定义创建可保留的会话。需要追问、查看待办或写入对账时使用。成员的业务工具闭包和模型不会被复制，调用方应按身份隔离私有外部状态。

### 显式会话映射

`sessions` 与 `members`、`leader`、`model`、`budget` 不能混用。以下索引、迭代、增删、广播、收集和快照操作针对 `Team(sessions)`。使用成员定义时，由团队在新会话内负责这些成员的调度。

`sessions` 是名称到独立绑定会话的映射。重复使用同一会话、未绑定会话或同一共享账户 ID 的不同实例会抛出 `ValueError`。`pool` 可选，不配置时宿主应限制批量规模。

`team[name]` 返回成员会话，`iter(team)` 按当前映射顺序遍历名称。成员名仅在当前团队中标识席位。访问权限和恢复所有者应以受信任的会话归属及业务记录为准。

`collect` 从排队开始即预留会话。同一会话的直接执行、另一团队的并发收集均不能越过该预留。待裁决状态不可导出。成员身份按会话实例和代次核对，离开后的同名加入不继承原席位。宿主需要串行积压时应使用有界队列。

### Team.join

```text
Team.join(name: K, session: AgentSession) -> None
```

绑定空闲会话。重复名称、活跃执行、已撤权或存在未决团队草稿会抛出 `ValueError`。新成员不会自动获得既往广播和其他成员历史。

### Team.leave

```text
Team.leave(name: K) -> None
```

移除成员，使排队任务失去原席位，向活跃执行提交撤权控制或使原会话失效。不存在的名称抛出 `KeyError`。同步返回不表示所有异步清理已完成。新加入的同名成员不会继承旧执行结果。原宿主保留处理未知写入的责任。

### Team.tell

```text
async Team.tell(text: str, *, to: Iterable[K] | None = None) -> dict[K, Receipt]
```

`to=None` 表示当前全体成员，定向传递须提供名称集合，单个字符串或字节串会抛出 `TypeError`。逐一验证访问权，并在发布前检查所有收件人的归属、待办及输入容量。

- 空闲成员直接提交一条用户消息。若该通知本身超过任一空闲收件人的 `history_chars`，发布前抛出 `ValueError`。连续通知淘汰时保留本次通知。活跃成员通过 `note` 接收，返回字典只包含活跃成员的回执。
- 存在待审批、未决草稿或已退出收件人时发布可能失败。权限失效、队列已满分别可引发 `ModelError`、`asyncio.QueueFull`。
- 回执表示进程内处理状态。业务消息 ID、重复投递与消费游标由宿主维护。

### Team.collect

```text
async Team.collect(
    prompts: Mapping[K, str],
    *,
    output: Structured[T] | type[T] | Callable[[K], Structured[T]] | None = None,
    context: Callable[[K], Sequence[Message]] | None = None,
    timeout: float | None = None,
    on_result: Callable[[K, AgentResult[T]], bool | None] | None = None,
) -> dict[K, AgentResult[T]]
```

并行收集独立结果，返回与输入键顺序一致的映射。同一成员不得重叠收集。已有活跃运行、待审批或草稿时抛出 `RuntimeError`。

| 参数 | 契约 |
| --- | --- |
| `prompts` | 每个成员独立的任务文本 |
| `output` | 统一结构化约束、结果类或按名称返回 `Structured` 的同步函数 |
| `context` | 按成员生成本次获准访问的消息序列，不直接追加为已提交历史 |
| `timeout` | 第一段覆盖入场、执行和回调前复核。异步汇总复核共享第二段等长时限。同步事务及取消清理可能延长实际等待 |
| `on_result` | 每项完成后调用的同步宿主决策函数。可能收到非成功结果，须先判断 `reason` |

### 提交协议

未提供回调时，成员执行先暂存增量，汇总时通过最终复核后才提交。提供回调时，框架在本席位复核后暂时追加增量，使回调能获取包含本轮内容的席位快照。此时传入的结果尚未标记为已提交。

| 成功回答的回调结果 | 会话行为 |
| --- | --- |
| `None` | 接受本轮，未声明外部送达 |
| `True` | 接受本轮并确认已实际交付 |
| `False` | 拒绝，撤销本轮追加及本轮引起的历史淘汰，返回 `rejected` |
| 异常 | 尝试撤销该席位追加，向上传播。其他席位已完成的宿主事务仍然有效 |

回调返回协程或其他类型会引发 `TypeError`。在同步接受事务内应再次校验资料版本、成员归属和业务决定 ID。拒绝结果无法撤销模型费用或已执行的工具。

### 部分失败

`timeout`、`unavailable`、`queue_full`、`revoked` 和 `rejected` 等结果可能隐藏正文、结构值、等待项及写凭据。已知的非正文执行事实仍可保留。回调之前超时的草稿未被接受。已接受后汇总复核失败，`committed` 仍可能为真。父任务取消或意外异常会清理其余子任务，可能没有完整返回字典。重启前以业务记录判断哪些决定已经生效。

### Team.snapshot

```text
Team.snapshot(*, only: Iterable[K] | None = None) -> dict[K, dict[str, Any]]
```

默认导出全部成员，也可用 `only=[name]` 在提交回调内导出变动席位。未决席位不能作为已经完成的决定导出。各会话须满足 [AgentSession.snapshot](core.md#agentsessionsnapshot) 的要求。共享账户及待办检查点单独存储。

## TeamSession

[源码](../../src/yawn_agent/team.py#L498)

```text
TeamSession(team: Team)
```

通常通过 `thread = team.session()` 创建。`thread.shared` 是这段协作唯一的 [SharedBudget](runtime.md#sharedbudget)。受信任的宿主可用 `thread[name]` 取得成员的 [AgentSession](core.md#agentsession-1)。同一会话上的后续目标会延续该成员的历史和共享账本。不要把宿主可读的私有会话直接交给其他成员。

### TeamSession.run

```text
async TeamSession.run(
    message: str, *, check: Callable[[AgentResult], str | None] | None = None,
    on_event: Callable[[Event], None] | None = None,
) -> AgentResult
```

一次只运行一个目标。已有运行或成员待办时抛出 `RuntimeError`。成员可以在任意一轮提出下列工具调用。模型只看到当前成员获准联系的目标枚举和公开的 `description`。没有可联系对象时不提供该工具。

```json
{"tasks":[{"to":"成本","task":"估算工时"},{"to":"体验","task":"复核取舍"}]}
```

一批中每位接收者只能出现一次。只传递各自的 `task`，可并行执行。调用者按成员名收到 JSON 对象，值是对应成员通过校验的最终文本，结构化文本仍是字符串。下一次请求同一成员时复用其会话。独立调用多个 `ask_team` 时按工具顺序执行。内部工具也经过原有参数校验、预算和投影。使用自定义 `project` 时保留希望模型看到的协作结果。

不会自动转发系统指令、其他人的消息、工具目录、原始回填或凭据。模型仍可能主动复述它看到的内容。涉及敏感数据时，先投影工具输出，再用 `Structured` 和 Python 规则约束允许交付的字段。队友的提问不改变接收者的权限。

- `check` 同步接收负责人通过结构校验、尚未正式接纳的结果。返回 `None` 接受，返回非空字符串则撤回负责人本轮历史并以该字符串解释阻碍。其他返回值抛出 `TypeError`。检查不会撤销已完成的成员任务、实际写入或消耗。需要模型修复字段时用 `Structured.validate`。
- `on_event` 同步接收 [Event](runtime.md#event)。`request` 标记 `new`、`follow_up`、`cycle` 或 `busy`，`response` 带回成员结束原因。`tool_done` 记录工具状态。`end` 只代表一次成员运行结束，团队结论看 `team_end` 或返回值。负责人结果里的计量只属于负责人。
- 正在等人的成员保留会话独占权并交还工作名额。返回后重新申请名额。等待链上的反向请求以 `cycle` 停止，另一分支正在使用的成员返回 `busy`，不会排队互等。

| 观察到的结果 | 宿主处理 |
| --- | --- |
| `stop`，`completed` 和 `committed` 为真 | 读 `text` 或 `require()`。仅保证已配置的校验通过 |
| `blocked` | 业务未达标。读 `text` 中的阻碍，`value` 为空 |
| `invalid_calls`、`invalid_output`、`tool_failed` | 检查授权范围、参数、结构校验或失败工具。工具失败后需同名、同规范化参数的调用成功才算重试解决 |
| `cycle`、`busy`、`queue_full`、`budget`、`timeout`、`unavailable` 等 | 任一依赖未完成则停止，不交付部分成果。按事件定位失败成员 |
| `waiting`、`unknown` 等 | 查看相关成员的 `recovery` 和检查点。审批或对账由宿主负责，队友不能代签 |
| 外部取消、未分类异常 | 先取消并等待子任务清理，再向调用方传播。检查未决写入，不能假设外部操作已撤销 |

显式会话支持通过 `await thread[name].resume(answers)` 继续该成员的待办。已退出的上层等待链不会自动重建。宿主核对成员交付后再决定如何继续，不能重新派发已完成的写入。需要跨进程恢复完整流程时，继续使用宿主事务和[显式检查点](recovery.md)。

## WorkerPool

[源码](../../src/yawn_agent/team.py#L50)

```text
WorkerPool(limits: Callable[[], tuple[int, int]], *, max_waiting: int | None = None)
```

`limits()` 返回总并发和每键并发，均须为正整数。入场与释放时读取限制。缩小上限不会中断既有运行。`max_waiting` 限制额外等待者，零表示只允许立即入场，省略时不另设队列上限。配置不合法时抛出 `ValueError`。

### WorkerPool.slot

```text
WorkerPool.slot(key: Hashable) -> AsyncContextManager[None]
```

异步上下文管理器，同时认领全局和单键名额。按等待顺序放行有资格的键，已饱和键不会阻塞其他可用键。只有确实需要排队且等待容量不足时抛出 `asyncio.QueueFull`。退出或取消时释放占用。等待用户或子任务前应先交还名额。

## ready_tasks

[源码](../../src/yawn_agent/team.py#L136)

```text
ready_tasks(
    dependencies: Mapping[str, Iterable[str]],
    *,
    completed: AbstractSet[str] = frozenset(),
    active: AbstractSet[str] = frozenset(),
) -> list[str]
```

验证依赖关系，按声明顺序返回全部前置任务已完成且不在 `active` 或 `completed` 的作业名。未知依赖引发 `ValueError`，环引发 `graphlib.CycleError`。不会认领或调度任务。

## run_team

[源码](../../src/yawn_agent/team.py#L155)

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

[源码](../../src/yawn_agent/concurrency.py#L17)

```text
async cancel_and_join(
    tasks: Iterable[asyncio.Future[Any]],
    *,
    pending: Iterable[asyncio.Future[Any]] = (),
) -> None
```

对 `tasks` 发出取消，连同已经在停止的 `pending` 一起等待。不会对 `pending` 再次请求取消。清理期间收到的父级取消会在等待结束后继续传播。子任务返回值与异常不作为本函数的返回值。

## run_blocking

[源码](../../src/yawn_agent/tools.py#L149)

```text
async run_blocking(function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T
```

通过线程执行同步函数并返回其结果。外层取消时保留线程占用，待同步工作真正结束后再传播取消。线程无法由该方法强制终止，底层 I/O 需另设时限。

## 验证依据

[自主协作](../../tests/test_collaboration.py) · [成员生命周期和调度](../../tests/test_team.py) · [多角色审核](../../tests/test_team_review.py) · [狼人杀恢复](../../tests/test_werewolf.py)

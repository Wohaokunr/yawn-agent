# 团队协作、并发与任务调度

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc6

`Team` 协调具备独立会话的长期成员。`WorkerPool` 控制运行容量。已有任务表和业务依赖的宿主可单独使用 `ready_tasks` 与 `run_team`。本页的 `K` 表示可哈希的成员或作业键。

## Team

[源码](../../src/yawn_agent/team.py#L194)

```text
Team(sessions: Mapping[K, AgentSession], *, pool: WorkerPool | None = None)
```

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

## WorkerPool

[源码](../../src/yawn_agent/team.py#L41)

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

[源码](../../src/yawn_agent/team.py#L127)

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

[源码](../../src/yawn_agent/team.py#L146)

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

[成员生命周期和调度](../../tests/test_team.py) · [多角色审核](../../tests/test_team_review.py) · [狼人杀恢复](../../tests/test_werewolf.py)

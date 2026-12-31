# 从 0.7.0rc7 或 rc8 迁到 0.7.0rc9

[版本档案](../README.md) · [使用指南](../../guide/README.md) · [公开 API](../../api/README.md)

这是本地源码候选。rc8 新增 `Simulation`，普通问答和原生 `RunPlan` 无需依赖它。rc9 有源代码不兼容变化，升级前在独立环境验证现有消费者。下面的修改针对 rc7 和 rc8 共有的接口。

## 先区分并发、显式收集和自主委派

同一组独立输入只需要限流、按键保序和异常退出清理时，直接 `await pool.map(agent.run, prompts)`。这里不创建团队，也没有按席位提交的约定。要分别保留失败并接纳或拒绝候选，请继续使用会话收集。

```diff
-from yawn_agent import Team
-group = Team(sessions, pool=pool)
+from yawn_agent import SessionGroup
+group = SessionGroup(sessions, pool=pool)
 await group.tell("本轮只核对事实")
 rows = await group.collect(prompts, on_result=accept)
```

`sessions` 为键到 `agent.session(...)` 的映射。`join`、`leave`、`tell`、`collect`、`snapshot`、按键取会话和遍历成员均由 `SessionGroup` 提供。接口不再混有仅供负责人运行的方法。回调同步返回 `None` 表示接受，`False` 表示拒绝，`True` 表示接受且已实际送达。拒绝只回滚候选历史，外部写入和费用仍要核对。

```diff
-reader = Agent(name="资料员", tools=[lookup], peers=[])
-writer = Agent(name="作者", peers=["资料员"])
-editor = Agent(name="编辑", peers=["作者"])
-team = Team(model=model, members=[editor, writer, reader], leader=editor)
+reader = Agent(name="资料员", tools=[lookup])
+writer = Agent(name="作者")
+editor = Agent(name="编辑")
+team = Team([editor, writer, reader], model=model, leader=editor,
+            peers={"编辑": ["作者"], "作者": ["资料员"]},
+            allowed_tools={"资料员": ["lookup"]})
 thread = team.session()
 result = await thread.run("写一份通知")
```

- `leader` 必须是 `members` 中的同一个定义。`peers` 以发起者为键，`allowed_tools` 以使用工具的人为键，两份映射分别生效。省略整张表表示允许所有可选项。传入表后缺行表示该成员没有该项权限，`{}` 对所有成员关闭该项授权。
- 旧代码如果混用了 `peers=None` 与显式列表，迁移时须为原先隐式放行的每一行列出除自己之外的成员。所有人都使用默认值时直接省略 `peers`。
- 同一份定义可以加入多个团队。每次 `team.session()` 分配新成员会话与共享账本。`thread[name]` 取得该成员的会话，`thread.recovery` 给出当前有待处理事项的成员。直接调用某个成员不会重获原委派席位。审批恢复可以核对原工具绑定，失效的委派不再执行。
- 写入、审批或追问保留 `thread`。`team.run(goal)` 仅适合无需继续的独立只读工作。不要用一次全新目标重试已派发的写入。授权范围不隔离应用自有的可变工具闭包、模型缓存或存储。

## 绑定会话与低层状态

```diff
-from yawn_agent import AgentRun, AgentSession
-state = AgentSession(messages=seed)
+from yawn_agent import AgentRun, SessionState
+state = SessionState(messages=seed)
 result = await AgentRun(agent, state, scope=owner).run(text)
```

标准对话直接使用 `chat = agent.session(scope=owner)`、`await chat.run(text)`。`chat.turn()` 用于流、干预和交付确认。`AgentSession` 仍可用于类型标注，创建入口是 `agent.session(...)`。低层 `SessionState` 不携带定义或权限，必须由宿主在运行时绑定。原生 `AgentRun(plan)` 仍用宿主上下文。一个状态同一时刻只属于一个执行或预留，同一代次不得跨作用域使用。

`binding`、`validate`、`owns`、`available_to`、`reserved`、`check_notice`、`tell`、`accept` 不再是会话公开协作协议。改用 `busy`、`recovery` 和组级投递与收集。在 `collect(..., on_result=...)` 同步事务内核验业务版本与交付条件。自行维护依赖、动态认领和结算的宿主仍可使用 `ready_tasks`、`run_team` 与 `pool.slot(key)`。

## 任务、恢复和计量

```diff
-state.checkpoint = state.checkpoint.resolved(outcome)
+state.reconcile(operation_id, outcome=outcome)
```

`operation_id` 必须来自当前 `state.uncertain.id`，并在目标端得到核实。`unknown` 保留阻塞。核实后重新读取 [`state.recovery`](../../api/core.md#agentsessionrecovery)。`discard` 也表示此引用已被消费，`clear` 表示代次失效且没有待办。恢复异常后先读会话和存储的最新版本。将外部答复交回宿主前必须保存，遇 `redeliver` 只交回原结果。成功写入后输出失败且无外部待答时，可以核对凭据后仅恢复推理。

- `run_id` 在创建执行时生成，`task_id` 成功领取前为空字符串。按任务 ID 更新累计量，切勿对恢复前后的快照求和。交付确认会复核原授权绑定、会话代次、结果身份与实时权限。
- 构造 `Event` 时 `status` 之后改用关键字参数，如 `Event("end", 0, status="stop", rounds=1)`。结果、事件与检查点共用累计量字段。共享账户保留输入、输出、尝试次数和已报告 token 下界。分项未知仍为 `None`。
- 检查点格式仍为 3，会话和共享账本格式仍为 1。旧共享账本缺失的分项无法补算。格式相同不保证模型、守卫、工具版本和作用域相符。用原环境完成或对账旧待办，保留原 wheel 与对应存档，停掉旧领取者后再启用新版本。禁止跨进程重复领取同一份快照。回退时同时恢复相匹配的包与状态。

可运行的迁移见[显式收集](../../guide/README.md#多成员协作)、[自主委派](../../../examples/editorial.py)、[手动恢复与代次边界](../../../tests/test_lifecycle_boundaries.py)和[原生接入](../../guide/README.md#接入已有应用)。

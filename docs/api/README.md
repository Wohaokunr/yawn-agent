# YawnAgent API 参考

[项目文档](../README.md) / YawnAgent 0.7.0rc10

本参考覆盖 Python 包 [`yawn_agent`](../../src/yawn_agent/__init__.py) 的 56 个顶层导出。按职责划分为十个领域。查找常用入口可先看[公开接口分层](surface.md)。`Route` 来自 `yawn_inference`，高级转换函数见[可选推理集成](inference.md)。

## 签名约定

- 签名描述公开调用方式，省略实例接收者和内部参数。`async` 方法需要等待，异步上下文管理器使用 `async with`。
- `*` 之后为仅限关键字参数，`/` 之前为仅限位置参数。工厂默认值显示为构造形式，实际为每个实例独立创建。
- `T`、`U` 表示类型变量，`K` 为可哈希键，`P` 为函数参数规格。会话单次输出重载合并展示，未指定时继承定义的默认输出类型。
- `None` 在预算字段表示未配置该维度上限，在用量计数中表示无法核实。回调的同步、异步约定不可互换。
- 源码链接定位本版定义。带下划线的内部字段与方法不作为扩展接口。执行顺序与返回原因见[运行生命周期](../architecture/lifecycle.md)。

## 接口索引

| 分类 | 公开类型、协议与函数 |
| --- | --- |
| [定义与会话](core.md) | [`Agent`](core.md#agent)、[`AgentSession`](core.md#agentsession-1)、[`AgentRun`](core.md#agentrun-1)、[`SessionState`](core.md#sessionstate) |
| [模型协议与结构化输出](model.md) | [`Model`](model.md#model)、[`ModelRequest`](model.md#modelrequest)、[`Message`](model.md#message)、[`Media`](model.md#media)、[`ToolSpec`](model.md#toolspec)、[`ToolCall`](model.md#toolcall)、[`Reply`](model.md#reply)、[`ModelError`](model.md#modelerror)、[`Structured`](model.md#structured)、[`ArgumentError`](model.md#argumenterror) |
| [运行条件、预算及事件](runtime.md) | [`Budget`](runtime.md#budget)、[`ToolLimits`](runtime.md#toollimits)、[`SharedBudget`](runtime.md#sharedbudget)、[`AgentRound`](runtime.md#agentround)、[`AgentResult`](runtime.md#agentresult)、[`Event`](runtime.md#event)、[`Receipt`](runtime.md#receipt) |
| [工具执行](tools.md) | [`tool`](tools.md#tool-函数)、[`Tool`](tools.md#tool)、[`Invocation`](tools.md#invocation)、[`CallCheck`](tools.md#callcheck)、[`ToolContext`](tools.md#toolcontext)、[`ToolOutput`](tools.md#tooloutput)、[`ReadCache`](tools.md#readcache)、[`call_key`](tools.md#call_key)、[`WriteLedger`](tools.md#writeledger)、[`WriteInProgress`](tools.md#writeinprogress) |
| [上下文与存储](context.md) | [`ContextWindow`](context.md#contextwindow)、[`ContextOverflow`](context.md#contextoverflow)、[`Results`](context.md#results)、[`anchored_window`](context.md#anchored_window)、[`Window`](context.md#window)、[`clip_message`](context.md#clip_message)、[`compact_tools`](context.md#compact_tools) |
| [审批恢复](recovery.md) | [`Wait`](recovery.md#wait)、[`Pending`](recovery.md#pending)、[`WriteReceipt`](recovery.md#writereceipt)、[`Checkpoint`](recovery.md#checkpoint) |
| [团队与调度](team.md) | [`SessionGroup`](team.md#sessiongroup)、[`Team`](team.md#team)、[`TeamSession`](team.md#teamsession-1)、[`WorkerPool`](team.md#workerpool)、[`ready_tasks`](team.md#ready_tasks)、[`run_team`](team.md#run_team)、[`cancel_and_join`](team.md#cancel_and_join)、[`run_blocking`](team.md#run_blocking) |
| [离散模拟](simulation.md) | [`Simulation`](simulation.md#simulation) |
| [宿主接入](host.md) | [`RunPlan`](host.md#runplan)、[`unique_json_fields`](host.md#unique_json_fields)、[`parse_arguments`](host.md#parse_arguments)、[`decode_arguments`](host.md#decode_arguments)、[`normalize_arguments`](host.md#normalize_arguments) |

## 方法索引

| 对象 | 方法及独立属性条目 |
| --- | --- |
| `Agent` | [`run`](core.md#agentrun)、[`session`](core.md#agentsession) |
| `AgentSession` | [`recovery`](core.md#agentsessionrecovery)、[`turn`](core.md#agentsessionturn)、[`run`](core.md#agentsessionrun)、[`resume`](core.md#agentsessionresume)、[`snapshot`](core.md#agentsessionsnapshot) |
| `SessionState` | [`reconcile`](core.md#sessionstatereconcile)、[`discard`](core.md#sessionstatediscard)、[`clear`](core.md#sessionstateclear) |
| `AgentRun` | [`run`](core.md#agentrunrun)、[`resume`](core.md#agentrunresume)、[`discover`](core.md#agentrundiscover)、[`activate`](core.md#agentrunactivate)、[`child`](core.md#agentrunchild)、[`stream`](core.md#agentrunstream)、[`steer`](core.md#agentrunsteer)、[`mark_delivered`](core.md#agentrunmark_delivered) |
| `Model` | [`complete`](model.md#modelcomplete) |
| `ToolSpec` | [`parameters`](model.md#toolspecparameters) |
| `Structured` | [`parse`](model.md#structuredparse) |
| `Budget` | [`load`](runtime.md#budgetload)、[`tightened`](runtime.md#budgettightened)、[`remaining`](runtime.md#budgetremaining) |
| `SharedBudget` | [`admission`](runtime.md#sharedbudgetadmission)、[`snapshot`](runtime.md#sharedbudgetsnapshot)、[`restore`](runtime.md#sharedbudgetrestore)、[`active`](runtime.md#sharedbudgetactive)、[`check`](runtime.md#sharedbudgetcheck)、[`claim`](runtime.md#sharedbudgetclaim)、[`offer`](runtime.md#sharedbudgetoffer)、[`begin`](runtime.md#sharedbudgetbegin)、[`settle`](runtime.md#sharedbudgetsettle) |
| `AgentResult` | [`require`](runtime.md#agentresultrequire)、[`cost`](runtime.md#agentresultcost) |
| `Receipt` | [`wait`](runtime.md#receiptwait) |
| `Tool` | [`normalize`](tools.md#toolnormalize)、[`accepts`](tools.md#toolaccepts)、[`restrict`](tools.md#toolrestrict) |
| `ToolContext` | [`progress`](tools.md#toolcontextprogress) |
| `WriteLedger` | [`claim`](tools.md#writeledgerclaim)、[`record`](tools.md#writeledgerrecord)、[`release`](tools.md#writeledgerrelease) |
| `ContextWindow` | [`fit`](context.md#contextwindowfit) |
| `Results` | [`current`](context.md#resultscurrent)、[`save`](context.md#resultssave)、[`project`](context.md#resultsproject)、[`query`](context.md#resultsquery)、[`clear`](context.md#resultsclear) |
| `Pending` | [`respond`](recovery.md#pendingrespond) |
| `Checkpoint` | [`dumps`](recovery.md#checkpointdumps)、[`load`](recovery.md#checkpointload) |
| `Simulation` | [`observe`](simulation.md#simulationobserve)、[`run`](simulation.md#simulationrun)、[`pause`](simulation.md#simulationpause)、[`stop`](simulation.md#simulationstop)、[`snapshot`](simulation.md#simulationsnapshot)、[`replay`](simulation.md#simulationreplay) |
| `WorkerPool` | [`slot`](team.md#workerpoolslot)、[`map`](team.md#workerpoolmap) |
| `SessionGroup` | [`join`](team.md#sessiongroupjoin)、[`leave`](team.md#sessiongroupleave)、[`tell`](team.md#sessiongrouptell)、[`collect`](team.md#sessiongroupcollect)、[`snapshot`](team.md#sessiongroupsnapshot) |
| `Team` | [`run`](team.md#teamrun)、[`session`](team.md#teamsession) |
| `TeamSession` | [`run`](team.md#teamsessionrun)、[`recovery`](team.md#teamsessionrecovery) |

数据记录的属性与运行期派生字段在各自的类型条目内列明。

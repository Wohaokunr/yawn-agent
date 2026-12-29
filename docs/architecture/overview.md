# 系统架构

[项目文档](../README.md) / YawnAgent 0.7.0rc4

## 定位与设计目标

YawnAgent 是面向 Python 异步应用的嵌入式 Agent 执行框架。核心包负责组织模型请求、校验工具提案、控制资源消耗、维护会话历史并提供可恢复的执行状态。框架由宿主应用直接调用，使用宿主的事件循环，无需启动独立服务。

| 设计目标 | 实现机制 | 约束与代价 |
| --- | --- | --- |
| 复用模型与工具定义，隔离对话状态 | `Agent` 与 `AgentSession` 分离 | 宿主按身份和可见范围分配会话。共用的客户端和工具闭包也必须满足隔离要求 |
| 对普通对话和原生宿主执行一致的限制 | `Agent` 与 `RunPlan` 共用 `AgentRun` | 原生计划自行管理消息、审批和业务事务 |
| 支持中断与接管 | 检查点保存执行位置、剩余工具提案、绑定及累计消耗 | 检查点涉及私密数据。持久存储、领取和过期策略由宿主实现 |
| 限制长对话的请求成本 | 模型窗口与会话留存独立配置，按完整交互选择历史 | 未配置长期留存上限时，总历史和完整快照仍会增长 |
| 保留已发生的执行事实 | 模型计量、写操作凭据、会话提交、业务接受与外部交付分别记录 | 任何单个成功标志都不足以证明跨系统事务已经完成 |

## 组件关系

```mermaid
flowchart TB
    Host["宿主应用"] --> Definition["Agent 定义"]
    Definition --> Session["AgentSession 会话"]
    Host --> Plan["RunPlan 原生协议"]
    Session --> Run["AgentRun 单次执行"]
    Plan --> Run
    Team["Team 成员协调"] --> Session
    Team --> Pool["WorkerPool 容量限制"]
    Run --> Budget["本任务计量 / SharedBudget"]
    Run --> Round["AgentRound 单轮条件"]
    Round --> Model["模型端口或计划回调"]
    Model --> Reply["Reply"]
    Reply --> Batch["提案预检与工具批次"]
    Batch --> Tool["工具函数或宿主派发"]
    Tool --> Replay["有序回填"]
    Replay --> Round
    Run --> State["Checkpoint"]
    Run --> Result["AgentResult"]
    State --> Store["宿主持久存储"]
    Result --> Host
```

图中箭头表示主要调用或数据流。模型端口、数据库连接、权限来源和外部交付通道由宿主创建并关闭。核心包仅依赖标准库。`yawn-agent-inference` 实现模型协议转换，`yawn-inference` 处理客户端、传输与重试。两者均为可选依赖。

## 源码模块

| 模块 | 主要职责 | 关键边界 |
| --- | --- | --- |
| [session.py](../../src/yawn_agent/session.py) | 定义复用、身份绑定、历史提交、快照恢复 | 同一会话只允许一次活跃执行 |
| [agent.py](../../src/yawn_agent/agent.py) | 运行生命周期、授权复核、模型与工具调度 | 持有单次运行的临时状态 |
| [engine.py](../../src/yawn_agent/engine.py) | `Budget`、`AgentRound`、`AgentResult` | 表达上限、请求条件和返回事实 |
| [budget.py](../../src/yawn_agent/budget.py) | 本任务累计、余额判定、共享账户 | 请求派发前检查，调用结束后结算 |
| [model.py](../../src/yawn_agent/model.py) | 消息、模型端口及回复 | 隔离供应商协议与核心执行 |
| [tools.py](../../src/yawn_agent/tools.py) | 函数绑定、工具结果、读缓存和写入登记 | 定义工具能力及执行约束 |
| [schema.py](../../src/yawn_agent/schema.py)、[typed.py](../../src/yawn_agent/typed.py) | 模式校验、类型推导、Python 值构造 | 静态检查与实际对象构造分离 |
| [batch.py](../../src/yawn_agent/batch.py) | 整批预检、已完成前缀和未执行后缀、原生计划 | 预检阶段不得产生外部副作用 |
| [context.py](../../src/yawn_agent/context.py) | 字符计量、交互配对、窗口选择与压缩 | 模型可见内容和长期留存分别控制 |
| [results.py](../../src/yawn_agent/results.py) | 大文本外置、授权检查和分段检索 | 文件存储与会话历史分离 |
| [events.py](../../src/yawn_agent/events.py) | 事件、流消费、干预回执 | 进程内观察和协调 |
| [checkpoint.py](../../src/yawn_agent/checkpoint.py) | 审批、写入凭据、可恢复状态及序列化 | 不持久化客户端、回调或供应商私有续接对象 |
| [team.py](../../src/yawn_agent/team.py) | 成员身份、分批调度、结果接受与回滚 | 各成员独立提交，宿主管理跨成员事务 |

## 对象所有权

| 对象 | 生命周期 | 创建与释放 | 主要状态 |
| --- | --- | --- | --- |
| `Agent` | 应用或配置版本 | 应用创建，按配置变更重新构造 | 模型、工具集合、固定指令、默认策略 |
| `AgentSession` | 单一身份的一段对话 | `Agent.session` 创建，应用持有 | 已提交历史、绑定的检查函数、未决检查点 |
| `AgentRun` | 一次运行或一次恢复 | `turn` 或构造器创建，结束后不可复用 | 当前阶段、临时消息、批次、计量、事件、结果 |
| `AgentRound` | 一轮推理 | 运行循环计算，进入模型前可再次收紧 | 序号、收尾条件、可用额度、本轮回调 |
| `Batch` | 一批工具提案 | 预检成功后创建，完成或转入检查点后释放 | 原回复、校验结果、审批答复、已完成输出 |
| `AgentResult` | 一次运行的返回值 | 由运行或团队生成，宿主按需留存 | 结束原因、提交状态、可见内容、累计消耗 |
| `Checkpoint` | 未决任务的一次可领取版本 | 运行生成，恢复、对账或放弃时消费 | 配对历史、待办、写入凭据、预算和绑定条件 |
| `SharedBudget` | 一组相关任务 | 宿主创建或恢复一次，相关运行共享 | 已用轮次、工具额度、总用量、活跃时间 |
| `Team` | 一组有明确身份的成员 | 宿主维护成员关系 | 独立会话映射与在途收集状态 |

`Agent`、`AgentRound`、`AgentResult` 等冻结数据类限制字段重新赋值，其引用的客户端、回调闭包和业务对象仍可能可变。框架没有为这些外部对象提供跨线程同步或深度隔离。

## 执行模型

| 项目 | 标准会话 | 原生执行计划 |
| --- | --- | --- |
| 入口 | `await session.run(message)` | `await AgentRun(plan).run()` |
| 模型输入 | 框架组装 `ModelRequest` | 宿主在 `complete(step)` 组装 |
| 工具校验 | `ToolSpec` 与函数绑定 | 宿主 `preflight` |
| 工具执行 | `Tool.execute`，可经过审批和写入登记 | 宿主 `execute` |
| 工具回填 | 框架按提案顺序构造消息 | 宿主 `replay` |
| 中断恢复 | `Checkpoint` 与 `session.resume` | 宿主业务记录与累计额度 |
| 最终提交 | 会话成功后提交，团队按接受策略提交 | 宿主提交原生状态与交付结果 |

自定义模型协议可直接实现 `Model`。需要保留原生多模态消息、平台工具协议或现有业务状态机时采用 `RunPlan`。两种入口共用模型调度、计量、整批检查、运行阶段与取消清理逻辑。

## 事务与信任边界

1. **模型输出**。正文、提案名称、参数和调用 ID 均为外部输入。静态预检通过只说明满足声明的模式与可见范围。
2. **授权**。宿主提供当前会话访问权、工具许可和审批引用。排队、等待用户或执行回调后授权可能变化，目标服务仍须在实际变更时校验资源所有权和版本。
3. **业务事务**。会话提交仅改变当前会话记录。外部写操作、业务记录、消息投递分属不同系统。框架无法提供跨系统的恰好一次执行保证。
4. **存储**。会话快照、检查点及外置结果均可能包含敏感信息。宿主负责访问隔离、完整性、保留期限、加密、独占领取和撤销旧副本。
5. **并发**。会话、共享账户和容量池按同一事件循环内的协作设计。多进程部署需额外使用具备所有权校验的共享存储。

## 相关规范

[运行生命周期](lifecycle.md) · [核心对象](../api/core.md) · [宿主接入](../api/host.md) · [恢复与持久化](../api/recovery.md)

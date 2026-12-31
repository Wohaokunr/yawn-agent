# 系统架构

[项目文档](../README.md) / YawnAgent 0.7.0rc7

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
    Definition --> Grant["不可变授权和构造选项"]
    Grant --> Session["AgentSession 会话"]
    Host --> Plan["RunPlan 原生协议"]
    Session --> Run["AgentRun 单次执行"]
    Plan --> Run
    Host --> Roster["Team 成员定义"]
    Roster --> Thread["TeamSession 任务范围"]
    Thread --> Team["Team._collect 成员调度"]
    Team --> Decision["预留与候选决定"]
    Decision --> Session
    Team --> Pool["WorkerPool 容量限制"]
    Run --> Budget["本任务计量 / SharedBudget"]
    Run --> Round["AgentRound 单轮条件"]
    Round --> Model["模型端口或计划回调"]
    Model --> Reply["Reply"]
    Reply --> Batch["提案预检与工具批次"]
    Batch --> Tool["工具函数或宿主派发"]
    Tool -->|ask_team| Thread
    Tool --> Replay["有序回填"]
    Replay --> Round
    Run --> Log["Transcript 未提交增量"]
    Log --> State["Checkpoint"]
    Session -->|领取与封存| State
    Batch -->|认领与结算| Budget
    Run --> Signals["Inbox 干预与回执"]
    Run --> Trace["Trace 事件与计时"]
    Run --> Result["AgentResult"]
    State --> Store["宿主持久存储"]
    Result --> Host
```

图中箭头表示主要调用或数据流。模型端口、数据库连接、权限来源和外部交付通道由宿主创建并关闭。核心包仅依赖标准库。`yawn-agent-inference` 实现模型协议转换，`yawn-inference` 处理客户端、传输与重试。两者均为可选依赖。

## 源码模块

| 模块 | 主要职责 | 关键边界 |
| --- | --- | --- |
| [definition.py](../../src/yawn_agent/definition.py) | 静态定义、授权绑定、模型请求 | 只传递本轮目录和余额，复用无筛选目录 |
| [concurrency.py](../../src/yawn_agent/concurrency.py) | 时限等待、兄弟任务取消与清理 | 不读取会话、工具或团队 |
| [session.py](../../src/yawn_agent/session.py) | 独占与预留、草稿接纳、历史提交、快照恢复 | 同一会话只允许一次活跃执行 |
| [agent.py](../../src/yawn_agent/agent.py) | 运行生命周期、授权复核、模型与工具调度 | 持有单次运行的临时状态 |
| [engine.py](../../src/yawn_agent/engine.py) | `AgentRound`、`AgentResult` 与中断信号 | 表达上限、请求条件和返回事实 |
| [budget.py](../../src/yawn_agent/budget.py) | `Budget`、本任务累计、余额判定、共享账户 | 请求派发前检查，调用结束后结算 |
| [model.py](../../src/yawn_agent/model.py) | 消息、模型端口及回复 | 隔离供应商协议与核心执行 |
| [tools.py](../../src/yawn_agent/tools.py) | 函数绑定、工具结果、读缓存和写入登记 | 定义工具能力及执行约束 |
| [schema.py](../../src/yawn_agent/schema.py)、[typed.py](../../src/yawn_agent/typed.py) | 模式校验、类型推导、Python 值构造 | 静态检查与实际对象构造分离 |
| [batch.py](../../src/yawn_agent/batch.py) | 整批预检、已完成前缀和未执行后缀、原生计划 | 预检阶段不得产生外部副作用 |
| [context.py](../../src/yawn_agent/context.py) | 字符计量、交互配对、窗口选择与压缩 | 模型可见内容和长期留存分别控制 |
| [results.py](../../src/yawn_agent/results.py) | 大文本外置、授权检查和分段检索 | 文件存储与会话历史分离 |
| [events.py](../../src/yawn_agent/events.py) | 事件、流消费、干预回执 | 进程内观察和协调 |
| [checkpoint.py](../../src/yawn_agent/checkpoint.py) | 审批、写入凭据、可恢复状态及序列化 | 不持久化客户端、回调或供应商私有续接对象 |
| [collaboration.py](../../src/yawn_agent/collaboration.py) | 成员声明、通信范围、协作工具和单次指派失败记录 | 只分发获准请求和接纳后的结果，沿用原有的收集与提交协议 |
| [team.py](../../src/yawn_agent/team.py) | 成员身份、分批调度、名额交还和结果收集 | 各成员独立提交，宿主管理跨成员事务 |

## 依赖方向

```mermaid
flowchart LR
    definition --> agent
    definition --> session
    agent --> session
    agent --> events
    agent --> batch
    agent --> concurrency
    session --> context
    session --> checkpoint
    batch --> concurrency
    batch --> checkpoint
    batch --> budget
    checkpoint --> budget
    budget --> tools
    budget --> engine
    engine --> model
    team --> collaboration
    collaboration --> tools
    team --> session
    team --> concurrency
```

图中选取会影响修改边界的运行时导入。定义创建运行实例，运行在执行时接收定义。会话经不可变绑定创建下一轮，静态类型引用不参与运行时导入。会话持有独占权，`Decision` 在收集阶段保留真实成员身份，接纳或回滚都在会话模块完成。模型适配器只依赖公开协议。`tests/test_architecture.py` 检查核心依赖、运行时循环和调度层越界访问。

## 对象所有权

| 对象 | 生命周期 | 创建与释放 | 主要状态 |
| --- | --- | --- | --- |
| `Agent` | 应用或配置版本 | 应用创建，按配置变更重新构造 | 模型、工具集合、固定指令、默认策略 |
| `AgentSession` | 单一身份的一段对话 | `Agent.session` 创建，应用持有 | 已提交历史、绑定的检查函数、未决检查点 |
| `_Binding` | 会话绑定期 | 由定义创建，随会话释放 | 静态工具上限、守卫和共享账户身份，不持久化可调用对象 |
| `Decision` | 一次成员预留 | 进入时将决定对象本身预留给会话，退出释放 | 工作任务、候选回合和接纳状态 |
| `_Usage` | 一个逻辑任务 | 新建或从当前游标恢复 | 本地累计值，在回复、错误和未决状态间使用同一份计量 |
| `WriteReceipt` | 一个操作 | 意图、派发、对账沿用一个操作 ID | 操作状态、提案位置和绑定，宿主另存目标证据 |
| `AgentRun` | 一次运行或一次恢复 | `turn` 或构造器创建，结束后不可复用 | 一次性入口、身份代次、控制、事件和最终结果 |
| `Transcript` | 一次执行 | 领取前校验当前游标，退出按需生成下一版本 | 待提交行、已见调用、写入证据和未结算批次 |
| `Selection` | 本次工具授权 | 由静态定义筛选，重新选择时清除读引用 | 活跃组、指定工具名、目录和可重用读取 |
| `Policy` | 本次调度 | 在截止时间确定后绑定，调用完成后释放 | 仅提供授权、停止、工具目录及输出投影等能力 |
| `Trace` 与 `Inbox` | 本次发布和控制 | 流提前关闭先解除队列，清理后终结回执 | 阶段计时、观察通道、排队输入及待交付回执 |
| `WorkerPool` | 同一事件循环 | 进入时按总量与键认领，离开时再准入 | 活跃计数和等待顺序，成员等候子任务时归还容量 |
| `AgentRound` | 一轮推理 | 运行循环计算，进入模型前可再次收紧 | 序号、收尾条件、可用额度、本轮回调 |
| `Batch` | 一批工具提案 | 持有提案，预检成功后纳入可恢复范围 | 原回复、校验结果、审批答复、已完成输出 |
| `AgentResult` | 一次运行的返回值 | 由运行或团队生成，宿主按需留存 | 结束原因、提交状态、可见内容、累计消耗 |
| `Checkpoint` | 未决任务的一次可领取版本 | 运行生成，恢复、对账或放弃时消费 | 配对历史、待办、写入凭据、预算和绑定条件 |
| `SharedBudget` | 一组相关任务 | 宿主创建或恢复一次，相关运行共享 | 已用轮次、工具额度、总用量、活跃时间 |
| `Team` | 一份可复用的成员定义或一组绑定会话 | 宿主维护成员关系 | 模型、成员范围、上限或独立会话映射 |
| `TeamSession` | 一个目标及显式追问 | 团队创建，宿主可保留 | 独立成员历史和共享账本。单次委派关系只在 Assignment 预留期间存在 |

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

## 临时状态与宿主边界

模型定义和工具模式可复用。会话持有唯一的活跃执行或团队预留及正式历史。未决逻辑任务只通过检查点移交，恢复时继承累计计量。本次执行的计时分段、读复用及输入回执不跨进程。临时纠错提示、重复统计、请求绑定和模型余额只在相应循环有效。待答与已答操作由当前批次统一持有。仅有并行槽位可能乱序时才记录当前组已开始的 ID，离开批次释放。

资料所有权、真实授权、跨进程排他认领、计费单价、目标去重键、业务提交和平台送达由宿主管理。动态资料通过本轮上下文注入。会话历史、正式摘要、结果文件和导出副本须在权限变化时分别清理。核心不调用额外的摘要模型。

## 相关规范

[运行生命周期](lifecycle.md) · [核心对象](../api/core.md) · [宿主接入](../api/host.md) · [恢复与持久化](../api/recovery.md)

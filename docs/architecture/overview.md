# 系统架构

[项目文档](../README.md) / YawnAgent 0.7.0rc10

## 定位与设计目标

YawnAgent 在宿主的 Python 异步事件循环中运行，核心仅依赖标准库。先按应用需要保留多久的状态选择入口。

| 需求 | 入口 | 保留对象 |
| --- | --- | --- |
| 一次只读问答 | `await agent.run(text)` | `Agent` 可供多个用户并发复用 |
| 连续对话、写入、审批或恢复 | `chat = agent.session(...)`，`await chat.run(text)` | 每个身份和对话范围各保留一个 `AgentSession` |
| 事件流、纠偏、取消或送达确认 | `run = chat.turn()` | 当次 `AgentRun`。恢复时创建新执行 |
| 沿用宿主原生消息和工具流程 | `await AgentRun(plan).run()` | `RunPlan` 和宿主业务记录 |
| 独立请求并发、限流、有序返回 | `await pool.map(work, items)` | 同一事件循环内共用 `WorkerPool` |
| 宿主指定发言人、问题和接纳规则 | `await group.collect(prompts)` | `SessionGroup` 引用已有会话 |
| 负责人自主委派 | `thread = team.session()`，`await thread.run(goal)` | `Team` 保存协作规则，`TeamSession` 保留私有会话和共享额度 |
| 按时间推进并统一结算 | `await simulation.run(steps)` | `Simulation` 保存已结算的世界状态和成员记忆 |

## 组件关系

```mermaid
flowchart TB
    Agent["Agent 定义"] -->|session| Chat["AgentSession"]
    Agent -->|一次只读任务| Run["AgentRun"]
    Chat -->|turn| Run
    Host["宿主"] --> Plan["RunPlan"]
    Plan --> Run
    Host --> Group["SessionGroup"]
    Team["Team 定义"] --> Thread["TeamSession"]
    Thread -->|为成员创建私有会话| Chat
    Thread -->|指派| Group
    Sim["Simulation"] -->|每次唤醒独立执行| Run
    Group -->|预留与接纳| Chat
    Group -->|可选| Pool["WorkerPool"]
    Host -->|map 或 slot| Pool
    Thread --> Shared["SharedBudget"]
    Run -->|计量| Usage["本地用量"]
    Usage -->|可选| Shared
    Run -->|自有模型或原生计划| Model["Model.complete 或 RunPlan.complete"]
    Run -->|Route| Models["外层任务的路由表"]
    Models --> Bridge["InferenceModel"]
    Bridge --> Client["Client 与连接池"]
    Client --> Endpoint["每次请求独立 Endpoint"]
    Endpoint -->|协议转换| Reply
    Model --> Reply["Reply"]
    Reply -->|工具提案| Batch["Batch"]
    Batch -->|ask_team| Thread
    Batch -->|按序回填| Run
    Run --> Result["AgentResult"]
    Run -->|暂停或待核对| State["Checkpoint"]
    State -->|验证后由新执行领取| Run
```

箭头表示主要调用和数据流。普通会话和协作成员使用同一个执行循环。`SessionGroup` 在成员的会话上暂存候选，`TeamSession` 负责解释委派关系和验收结果。`WorkerPool` 只分配容量。`Simulation` 收集本步意图后调用宿主世界的 `advance`，结算成功才发布新状态。

## 源码模块

| 模块 | 职责与边界 |
| --- | --- |
| [definition.py](../../src/yawn_agent/definition.py) | `Agent`、`AgentSession` 与冻结的会话授权，创建执行、组装请求、导出和恢复会话快照 |
| [session.py](../../src/yawn_agent/session.py) | `SessionState` 持有历史、执行权、代次和待办。`Decision` 管理一次成员预留和候选 |
| [agent.py](../../src/yawn_agent/agent.py) | `AgentRun` 协调请求、工具批次、干预、暂停和退出。`Transcript` 保留本次未提交的增量 |
| [engine.py](../../src/yawn_agent/engine.py) | `AgentRound`、`AgentResult`、累计计量字段与中断信号 |
| [budget.py](../../src/yawn_agent/budget.py) | `Budget` 规定上限。本地和共享账本共用余额检查、请求限制和模型用量结算 |
| [integrations](../../src/yawn_agent/integrations/__init__.py) | 校验模型类型，在一次外层任务中延迟建立和关闭路由资源 |
| [integrations/inference.py](../../src/yawn_agent/integrations/inference.py) | 可选的消息、工具、流回调、用量与失败映射 |
| [model.py](../../src/yawn_agent/model.py) | 消息、单次请求、模型协议、回复和模型错误 |
| [batch.py](../../src/yawn_agent/batch.py) | 批量预检、审批、派发、候选工具目录、有序结算、恢复后缀和 `RunPlan` |
| [tools.py](../../src/yawn_agent/tools.py) | 工具函数绑定、副作用声明、读复用、写入登记和结构化输出 |
| [schema.py](../../src/yawn_agent/schema.py)、[typed.py](../../src/yawn_agent/typed.py) | 模式校验、类型推导和 Python 值构造 |
| [context.py](../../src/yawn_agent/context.py) | 按完整交互裁剪模型上下文和会话留存，两者可独立设限 |
| [results.py](../../src/yawn_agent/results.py) | 大文本外置、授权检查和分段检索 |
| [events.py](../../src/yawn_agent/events.py) | 流式事件、阶段计时、干预输入和进程内回执 |
| [checkpoint.py](../../src/yawn_agent/checkpoint.py) | 审批答复、写入凭据、可领取版本及序列化 |
| [concurrency.py](../../src/yawn_agent/concurrency.py) | 有界并发、容量池、时限、中断和清理，另提供宿主任务图调度 |
| [collaboration.py](../../src/yawn_agent/collaboration.py) | 固定成员、通信方向、业务工具上限和委派工具的输入模式 |
| [team.py](../../src/yawn_agent/team.py) | `SessionGroup` 统一广播、收集与复核。`Team` 和 `TeamSession` 组织自主协作 |
| [simulation.py](../../src/yawn_agent/simulation.py) | 可选的分步编排、局部观察、意图收集和重放。世界规则由宿主实现 |

## 依赖方向

```mermaid
flowchart LR
    simulation --> agent
    simulation --> concurrency
    simulation --> integrations
    team --> integrations
    agent --> integrations
    definition --> integrations
    integrations -.仅使用路由时.-> inference["integrations.inference"]
    inference --> model
    inference --> yawn_inference
    simulation --> definition
    team --> definition
    team --> collaboration
    team --> session
    team --> concurrency
    collaboration --> tools
    definition --> agent
    definition --> session
    agent --> session
    agent --> events
    agent --> batch
    agent --> concurrency
    session --> context
    session --> checkpoint
    session --> concurrency
    events --> concurrency
    batch --> concurrency
    batch --> checkpoint
    batch --> budget
    checkpoint --> budget
    budget --> tools
    budget --> engine
    engine --> model
```

图中选取影响修改边界的运行时导入。`AgentSession` 继承 `SessionState`，直接在同一份状态上创建 `AgentRun`。执行层通过参数接收定义，类型提示中的反向引用只用于静态检查。并发层独立于会话和模型，协作层通过工具回调发起委派。核心的运行时依赖和跨层访问规则见[架构检查](../../tests/test_architecture.py)。

## 对象所有权

| 状态由谁持有 | 在何处改变 | 持续到何时，怎样恢复 |
| --- | --- | --- |
| `Agent` 的模型、指令、工具和默认限制 | 构造时确定 | 可跨用户复用。配置变更时另建定义 |
| `AgentSession` 的身份范围和授权 | `Agent.session(...)` 建立 `_Binding` | 在这段对话中固定。恢复时由宿主重新提供守卫和共享账户 |
| `SessionState` 的提交历史、独占权、代次和检查点 | `_claim` 领取，`_publish` 发布，`_release` 释放 | 按会话保留。宿主直接管理原始状态时可把它交给 `AgentRun`，普通对话直接使用绑定会话 |
| 逻辑任务的 `task_id`、已见调用和本地累计量 | 首次取得执行权后创建。`Transcript` 与 `_Usage` 在运行中更新 | 暂停后由 `Checkpoint` 移交。成功或明确放弃时结束 |
| `AgentRun` 的 `run_id`、收件箱、事件、截止时刻和当次结果 | 构造时生成 `run_id`，执行时绑定计时与控制 | 每次执行独立创建。已消费的执行不能复用 |
| 外层任务的 `Models` | 第一轮获准推理时按完整 Route 查找或创建 Client | 子任务借用，同一任务的所有子执行退出后关闭。外部 Model 不接管 |
| 一次模型请求的可见消息、工具和余额 | `_request` 准备，`_infer` 入场后复核 | 调用结束即结算，保留的请求对象不再持有可用的执行回调 |
| `Batch` 的原始位置、审批答复、已启动调用和完成前缀 | 预检、审批、派发和按序结算 | 中断时将仍需处理的后缀及原位置保存到检查点 |
| `WriteReceipt` 的操作 ID 和状态 | 写入前登记意图，执行后记录结果，未知时由宿主核对 | 同一操作沿用同一个 ID。失权后仍保留必要的对账信息 |
| `SessionGroup` 的席位和 `Decision` 的候选 | 加入和离开发生在组内。会话独占预留，经复核接纳或回滚 | 候选只在本次收集有效。清空或离开使旧代次失效，同名加入无法继承旧任务 |
| `Team` 的协作关系和 `TeamSession` 的私有成员会话 | 定义时固定 `peers` 与 `allowed_tools`，每次 `team.session()` 新建成员会话 | 同一段协作延续各人历史。单次指派才持有上级关系、借用的名额和未解决工具失败 |
| `SharedBudget` 的用量和活跃时间 | 获准派发时认领，模型结束时结算 | 相关执行共用同一实例。恢复时同一账户 ID 只恢复一次 |
| `WorkerPool` 的活跃数和等待顺序 | `slot(key)` 同时认领总量与每键名额 | 退出时释放。嵌套委派先交还名额，返回时重新取得 |
| `Simulation` 的世界、成员记忆和记录 | `_settle` 成功后统一发布 | 每次决策独立执行。只有 `snapshot()` 导出完整历史。`replay` 用可信记录重建，不重复推理 |

## 执行模型

| 环节 | 标准会话 | 原生执行计划 |
| --- | --- | --- |
| 入口 | `await session.run(message)` | `await AgentRun(plan).run()` |
| 模型输入 | 框架组装 `ModelRequest` | 宿主在 `complete(step)` 组装 |
| 工具校验 | `ToolSpec` 与函数绑定 | 宿主 `preflight` |
| 工具执行 | `Tool.execute`，可经过审批和写入登记 | 宿主 `execute` |
| 工具回填 | 框架按提案顺序构造消息 | 宿主 `replay` |
| 中断恢复 | `Checkpoint` 与 `session.resume` | 宿主业务记录与累计额度 |
| 最终提交 | 普通会话成功后提交，成员候选由收集方接纳 | 宿主提交原生状态与交付结果 |

两种入口共用模型调度、计量、整批检查、执行阶段与取消清理。宿主已有任务图时，`ready_tasks` 计算依赖，`run_team` 根据动态认领结果推进，并在权限仍有效时先结算已成功的同伴。独立批量任务可直接使用 [WorkerPool.map](../api/team.md#workerpoolmap)。

## 事务与信任边界

1. 模型返回的工具名、参数和调用 ID 都是外部输入。预检后，排队、审批和回调仍可能改变权限。目标服务应在实际变更时校验归属和版本。
2. `SessionGroup.collect` 会预留全部受理会话。没有回调时，最终复核成功才提交。有 `on_result` 时，宿主在临时追加历史期间同步决定是否接纳、是否确认送达。后续失权可隐藏正文，已发生的写入和计量仍然有效。
3. 团队只把委派文本发送给获准成员。等待期间释放名额，保留发送者的会话独占权。返回时复核发送者和目标代次。成员审批、外部写入与对账由对应成员的会话和宿主处理。
4. 会话提交、目标系统写入、业务接纳和平台送达分别发生。宿主负责幂等键、交付确认、跨进程独占领取、存储隔离和撤销旧副本。

## 临时状态与宿主边界

恢复时先核对授权、输出约束、工具绑定和审批答复，再原子领取当前检查点。新执行继承逻辑任务身份、既有消耗、工具位置和写入凭据，重新建立控制通道、截止时刻与请求绑定。对结果未知的写入，先用 `uncertain.id` 在目标端核验，按核验结果对账后再查看 `recovery`。

流提前关闭时继续排空队列，避免已阻塞的发布者无法退出。撤席和清空先使旧代次失效。运行、预留与时限通过当前工作者发出中断，已在收尾的工作只需等待。正在执行的同步线程需要等到底层函数真正结束。

传入 `Route` 时框架管理当次任务使用的连接。自定义模型、外部注入的 Client、工具闭包、数据库和交付连接由宿主管理。会话历史、检查点、摘要、外置结果和导出副本各有保留与清理义务。核心不加载 SDK。可选 [`yawn_agent.integrations.inference`](../api/inference.md) 在两种请求类型间转换。`yawn-inference` 独立负责客户端、提供方协议、传输与重试，完全不依赖 Agent。

## 相关规范

[运行生命周期](lifecycle.md) · [核心对象](../api/core.md) · [协作与调度](../api/team.md) · [宿主接入](../api/host.md) · [恢复与持久化](../api/recovery.md) · [分步模拟](../api/simulation.md)

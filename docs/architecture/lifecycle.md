# 运行生命周期与状态约束

[项目文档](../README.md) / YawnAgent 0.7.0rc10

一次只读问答用 `await agent.run(text)`。需要多轮交互、审批或写入时保留 `session = agent.session(...)`。文字预览传 `on_text`。需要事件流、实时干预或确认送达时，再用 `run = session.turn()` 取得本次执行句柄。所有入口最终进入同一个 `AgentRun._start`。下划线方法仅用于定位实现。

| 状态归谁 | 何时创建和结束 | 交接方式 |
| --- | --- | --- |
| [Agent](../../src/yawn_agent/definition.py#L41) | 构造时冻结默认配置与工具目录，供多个用户复用 | 每个身份使用独立会话，外部注入的模型和业务资源由宿主管理 |
| [AgentSession](../api/core.md#agentsession-1) | `agent.session()` 创建 [SessionState](../api/core.md#sessionstate) 的子类实例，绑定模型、范围、工具上限和宿主检查 | 会话持有正式历史、当前执行、预留、代次和当前检查点。底层宿主也可直接将 `SessionState` 传给 `AgentRun` |
| 逻辑任务 | 首次取得执行权时创建，完成或放弃后结束 | 中断时由 `Checkpoint` 保存任务身份、历史、已见提案、待执行后缀、审批、写入事实与累计消耗 |
| [AgentRun](../../src/yawn_agent/agent.py#L61) | 每次尝试使用一个句柄。执行期由 `Transcript` 持有未提交增量，`Batch` 持有本批提案、答复与结算位置 | 结束时提交完整回合、交出候选或保存待办。恢复重建运行、收件箱、事件流与截止时刻 |
| 单次模型请求 | 当轮组装上下文和可见工具，取得额度后调用端口，退出时结算 | 请求回调只在调用期间有效。传输重试由端口计量，原生 `RunPlan` 由宿主提供上下文与回填 |
| 成员协作 | `SessionGroup` 登记席位，每次收集创建短期 `Decision` 预留。`Team` 定义关系，每个 `TeamSession` 创建一组私有会话和共享账户 | 成员会话保存各自的历史，收集结束释放预留。`WorkerPool` 仅控制执行容量 |

## 任务和连接

1. [定义](../../src/yawn_agent/definition.py)核对异步模型实例或 `Route`。构造定义、会话和团队不申请网络资源。只有成员尚待继承模型或准备重放时可保留空值。静态工具绑定与模型输入分开。
2. 最外层 `AgentRun._start`、`SessionGroup._collect` 或 `Simulation.run` 拥有一个[异步退出栈](../../src/yawn_agent/integrations/__init__.py)。`TeamSession` 通过成员收集传递同一个栈。普通子运行、嵌套委派和模拟的多步决策都从所属任务借用。会话只记业务状态，每次独立执行重新绑定。
3. `_context` 准备输入后才等待共享 Token 计量锁。`_infer` 再检查授权、余额、实际可见工具、输入估算和截止时间。只有准备发送的请求才会调用 `bind`。自定义模型直接调用。路由按完整冻结配置查表，条目只保留在内存中。查找、登记关闭回调、发布和首次 SDK 池查找之间都没有异步切换点。SDK 初始化失败不会发布无效 SDK 对象。连接复用不会锁住网络调用。
4. [推理集成](../../src/yawn_agent/integrations/inference.py)将本次的 `ModelRequest` 转成 `Request`。每次交换有独立的工具参数、访问检查、尝试次数、用量和 Endpoint。只共享不可变配置及连接。会话、身份、工具授权、回调、临时续接和业务状态互相隔离。不要把包含凭据的配置对象写入日志或存档。
5. `on_text` 和事件流都经同一模型请求传递。推理库按序收集增量并等待回调，未完成的工具调用不能派发。预览发布后不会重新发送请求。回调异常原样抛出。结构化输出与 `dry_run` 不发布模型草稿。
6. 执行退出时先清理流和子任务，再关闭栈内自建 Client。结束原因包括正常、失败、超时、取消、撤权、暂停和等待审批。外部注入的资源不登记关闭。恢复校验仍由会话与检查点负责，绝不持久化连接、任务或锁。长期复用见[服务接入](../guide/advanced.md)。

## 标识与作用域

| 标识 | 作用域 | 变化条件 |
| --- | --- | --- |
| `team_id` | 团队内的一段协作 | 同一个 `TeamSession` 使用同一个共享账本 ID，独立目标重新创建 |
| `scope` | 宿主身份及可见范围 | 由宿主绑定。恢复要求与原所有者匹配 |
| `task_id` | 一项框架任务 | 取得执行权前为空，新任务领取时生成，恢复时沿用 |
| `run_id` | 单次执行 | 每次构造运行对象重新生成 |
| `step.index` | 任务内的推理位置 | 从零计数。恢复工具后缀时继续使用原提案对应轮次 |
| `ToolCall.id` | 模型协议关联 | 配对工具提案与结果。已见 ID 用于拒绝重复提案标识 |
| `Pending.id` | 一次审批或外部交接 | 与提交答复的等待项对应 |
| `WriteReceipt.id` | 目标端操作 | 同一次派发在写前、写后及对账期间保持一致 |
| `Checkpoint.id` | 一个可接管的状态版本 | 重新暂停、核实未知结果或更换同意记录时产生新 ID。仅封存本次暂停的最终耗时可沿用 ID |

宿主应另行保存业务任务 ID 和渠道交付 ID。独立提交相同文本会创建不同任务。

## 执行时序

```mermaid
sequenceDiagram
    participant H as 宿主
    participant S as AgentSession
    participant R as AgentRun
    participant U as 预算账本
    participant B as Batch
    participant M as Model
    participant T as Tool
    H->>S: session.run(message) 或 resume(answers)
    S->>R: 创建并启动一次执行
    opt 接续任务
        R->>R: 校验检查点绑定和答复
    end
    R->>S: 取得独占权，接管待办
    loop 仍有推理或工具工作
        R->>R: 处理控制、检查余额
        opt 没有待执行的工具后缀
            R->>R: 组装上下文
            R->>U: 排队后复核授权与共享额度
            R->>M: complete(request)
            M-->>R: Reply 或异常
            R->>U: 结算已知或未知用量
        end
        alt 新提案或恢复后缀
            R->>B: 整批预检、逐项授权及审查
            alt 等待审批
                R->>S: 保存待办与已结算前缀，退出循环
            else 允许执行
                B->>U: 认领工具额度
                B->>T: 执行已批准操作
                T-->>B: 工具结果
                B-->>R: 结算写入凭据，交回有序前缀
            end
        else 最终文本
            R->>R: 输出校验及最终授权
        end
    end
    opt 已获得可接受答案
        R->>S: 正式提交或暂存团队草稿
    end
    R->>S: 封存未决事实、释放执行权
    R-->>H: 返回结果或传播异常
```

`waiting` 与 `paused` 都会结束本次执行。等待人工答复期间不占用工作槽。恢复先处理剩余工具后缀，再按需请求模型。直接调用 `AgentRun.run` 时，运行对象已由调用方创建。

## 团队如何等待和交付

[TeamSession](../../src/yawn_agent/team.py#L357) 按 `Team` 的 `peers` 和 `allowed_tools` 绑定各成员的通信范围与可用工具。负责人和接收者都通过 [SessionGroup._collect](../../src/yawn_agent/team.py#L210) 运行。模型提出 `ask_team` 时，先按该成员的目录预检目标，再记录接收者代次并通知观察者。发出任务和返回答复前都要复核代次，避免同名新席位接到旧任务。

[等待子任务](../../src/yawn_agent/team.py#L420) 时保留会话独占权并交还工作槽，子任务继承同一截止时刻。成功后父任务重新取得槽位，复核权限，再按接收者名称将答复回填。请求尚未返回的祖先以 `cycle` 停止，已返回成员可以接收新一轮修订。

原工具保留自身绑定。一次委派按工具名与调用前的规范化参数记录失败，相同操作重试成功才移除。其他任务和手工回合互不影响。仍有失败返回 `tool_failed`，负责人候选未通过 `check` 返回 `blocked`。详见[协作与验收](../api/team.md#teamsessionrun)。

## 审批、派发和接管

```mermaid
sequenceDiagram
    participant H as 宿主
    participant S as 会话
    participant R as 一次运行
    participant B as 批次
    participant T as 工具或目标
    R->>B: 预检并关联本轮目录
    R->>H: 许可和审批要求
    alt 需要等待
        B-->>R: 已完成前缀、原位置和待答项
        R->>S: 保存待办并释放会话
        H->>R: 新运行提交待答 ID 和答复
        R->>S: 同步领取当前版本
        R->>B: 接管原提案后缀和答复
        R->>H: resumed 后复核权限及版本
    end
    alt 外部操作已经完成
        R->>R: 按原待答 ID 登记，授权后投影
    else 获准的本地写入
        R->>H: 有持久化时先保存意图
        R->>T: 排队或保存后复核再派发
        T-->>R: 实际结果或不确定状态
        R->>H: 有持久化时更新凭据
    end
    R->>B: 按提案次序接纳投影
    R->>S: 提交完整回合或保留可接管状态
```

恢复校验不通过时不使用原答案继续推理。撤权只留下对账所需的最少信息。若投影前再次中断并要求 `redeliver`，宿主应重交原始结果，禁止再次执行业务操作。第一次提案在派发前暂停且尚未形成前缀或待办时，恢复会重新推理。已接管批次即使立即暂停也保留接收的答复。纠偏与外部结果同时到达时，待办中原先同意的本地写入需要重新确认，未进入上下文的纠偏回执为 `unconsumed`。

保存回调或最后复核期间到达的纠正同样使旧的本地同意失效。若已有检查点写入，宿主会收到新 ID 的替换保存。限时任务还会在占有会话期间补存包含首次保存耗时的版本，交出审批请求前再次核对时限和权限。补存失败应先核实持久版本，禁止直接沿用旧同意。详见[同步保存与最终封存](../api/recovery.md#同步保存与最终封存)。

## 成员的预留与接纳

```mermaid
sequenceDiagram
    participant H as 宿主
    participant T as SessionGroup.collect
    participant P as WorkerPool
    participant D as Decision
    participant S as 成员会话
    H->>T: 成员和各自任务
    T->>D: 预留指定会话和代次
    T->>P: 有容量限制时按成员申请
    T->>D: 提交本次任务
    D->>S: 启动一次运行
    S-->>D: 暂存完整候选回合
    T->>P: 释放执行名额
    T->>D: 身份复核并接纳
    opt 有同步接纳回调
        D->>H: 候选结果和可保存历史
        H-->>D: 接受、拒绝或抛错
    end
    D->>S: 保留提交或回滚草稿
    T-->>H: 按输入顺序返回
```

`SessionGroup.collect` 先预留本批全部席位，再按容量派发。没有 `on_result` 时，只提交最终复核通过的完整候选。提供回调时，宿主能在同步回调中读取包含该候选的历史。返回 `False` 拒绝，抛错回滚该候选并向上传播。返回 `None` 表示接纳，`True` 还确认结果已经送达。已接纳的成员不因其他成员失败而自动回滚。若需要跨成员原子提交，由宿主自行划定事务。

普通输入只需限流和有序返回时用 `WorkerPool.map`。它与成员收集复用 [有界调度](../../src/yawn_agent/concurrency.py#L116)，没有成员身份、授权与候选提交步骤。按时间推进的 [Simulation](../../src/yawn_agent/simulation.py#L174) 则用同一有界调度器为唤醒的居民分别创建独立执行，收集意图。它不需要席位预留或历史提交。世界和参与者记忆在 [统一结算](../../src/yawn_agent/simulation.py#L209) 成功后更新。

## 执行阶段与内部方法

| 阶段 | 主要实现 | 进入条件及状态变化 |
| --- | --- | --- |
| 取得会话 | [`AgentRun._start`](../../src/yawn_agent/agent.py#L819)、[`SessionState._claim`](../../src/yawn_agent/session.py#L90) | 检查单次使用、会话占用、绑定、代次和未决写入。恢复时消费旧检查点，承接累计量和已见提案 |
| `prepare` | [`_advance`](../../src/yawn_agent/agent.py#L978)、[`_context`](../../src/yawn_agent/agent.py#L489) | 检查控制和本任务余额，注入待处理输入，计算收尾条件与本轮上下文 |
| `queue`、`inference` | [`_request`](../../src/yawn_agent/agent.py#L546)、[`_infer`](../../src/yawn_agent/agent.py#L622) | 进入共享计量区间后再次核对权限、额度与时限，调用前计入轮次，退出时结算用量 |
| `preflight` | [`_process`](../../src/yawn_agent/agent.py#L1079)、[`Batch.prepare`](../../src/yawn_agent/batch.py#L97) | 新提案与恢复后缀共用整批预检。预览到此结束 |
| `authorization` | [`Batch.execute`](../../src/yawn_agent/batch.py#L373)、[`Batch.resolve`](../../src/yawn_agent/batch.py#L465) | 复核许可、动态可用性、审批引用和已有操作。授权等待后复查当前目录及停止信号，包括接收外部结果时 |
| `waiting`、`persist` | [`_park`](../../src/yawn_agent/agent.py#L717)、[`_snapshot`](../../src/yawn_agent/agent.py#L767) | 配对已完成前缀，保存待办与累计状态。写入前后也可单独进入持久化阶段 |
| `execute`、`project` | [`Batch.dispatch`](../../src/yawn_agent/batch.py#L521)、[`record`](../../src/yawn_agent/batch.py#L660) | 认领额度、派发工具、更新写入凭据，再转换模型可见结果 |
| `replay` | [`_replay`](../../src/yawn_agent/agent.py#L692) | 按原始提案顺序回填已结算的连续前缀。原生计划的成功工具名在宿主回填并完成授权复核后生效 |
| `validate` | [`Structured.parse`](../../src/yawn_agent/tools.py#L399) | 验证最终输出。允许纠错时只追加最近一次诊断并关闭工具 |
| `commit` | [`SessionState._publish`](../../src/yawn_agent/session.py#L153)、[`_accept`](../../src/yawn_agent/session.py#L255) | 普通会话提交完整增量，成员候选等待接纳。原生计划由宿主提交 |
| 退出 | [`_finish`](../../src/yawn_agent/agent.py#L1149)、[`_seal`](../../src/yawn_agent/session.py#L128) | 封存待办并按需补存，归还执行权、结算输入回执、清理临时配置和读缓存，最后发布结束事件 |

`phase` 描述结果生成时的阶段。恢复位置由检查点确定。多个阶段可重复进入。诊断应同时使用结果、会话检查点和业务记录。

模型请求和工具上下文的回调只在所属调用内有效。普通观察回调异常被隔离，宿主提交、审批和持久化失败仍向调用者传播。

## 预算判定

对配置了累计 token 上限的正常模型回复，余额等于有效上限减去可核实的累计用量。本任务与共享账户都须满足下一步条件。

| 余额 | 接受合格最终回答 | 开始后续普通推理或工具流程 |
| --- | --- | --- |
| 正数 | 允许 | 仍需检查轮数、工具上限、时间与授权 |
| 零 | 允许 | 停止，原因为 `budget` |
| 负数 | 停止，保留真实超额 | 停止，原因为 `budget` |
| 未知 | 停止，原因为 `usage_missing` | 停止，原因为 `usage_missing` |

准备阶段的余额只代表当时状态。模型排队、线程排队、审批或回调期间，其他成员可能使用剩余额度，因此派发前需要复查。恢复和纠错沿用累计量。同一任务各次执行结果记录累计数，汇总时不得再次相加。

一次模型请求可有多次传输尝试。`Reply` 和 `ModelError` 走同一结算路径，总量、输入、输出和尝试次数分别累计。若首轮报告 5 个 token，下一轮仅确认部分用量 2，账户的 `tokens` 为 `None`，`reported_tokens` 为 7。该下界不能用于推算余额。

工具提案计入 `proposals`，本地派发前或外部交接时认领共享 `calls`。任务 `calls` 记录已记账的调用位置，本地写入在写前保存时已占用位置。拒绝、复用或外部回填也会在结算时占用位置。`dispatched` 记录本地派发次数，写前快照经目标端核实为已执行时可补记派发。

## 怎样读计量

`AgentResult.rounds` 计入已开始的模型轮，`attempts` 是实际传输前观察到的尝试，缺失为 `None`。`calls` 为工具提议位置，`dispatched` 和 `reused` 记录实际派发和复用。`input_tokens`、`output_tokens` 与 `tokens` 的未知值不能替换为零，`reported_tokens` 是可核实的下界。结合 `reason` 判断停止原因。

计量锁从排队完成一直覆盖到 `settle`，包括最终授权复核、输出限额和模型内部重试。动态上下文和工具执行均在外部。`queue` 仅记录在本层等待计量的时间，`authorization` 记录重新核权等工作，`inference` 包含绑定、协议编码、SDK 和网络等待。传输层另有队列时用 `RequestQueue.snapshot()` 核对，不能把整段模型耗时解释为服务端生成时间。工具耗时及其他阶段见[事件与结果](../api/runtime.md)。

## 结果与异常

| `reason` | 含义 | 调用方处理 |
| --- | --- | --- |
| `stop` | 模型正常完成 | 检查 `committed`、输出值及业务接受状态 |
| `stopped` | 工具要求终止或派发许可拒绝等 | 核对已执行操作，不假定存在最终助手答复 |
| `waiting`、`paused` | 等待业务答复或暂停 | 保存未决状态，使用新的运行对象恢复 |
| `preview`、`planned` | 预览文本或工具提案 | 仅用于检查，未正式派发或提交会话 |
| `budget`、`usage_missing` | 无法继续消费或用量不可核实 | 保留账本，检查上限与供应商计量 |
| `context_limit` | 上下文无法容纳或工具历史无效 | 检查保护边界、配对和固定输入 |
| `empty`、`invalid_calls`、`invalid_output` | 正文、提案或结构化输出不满足约束 | 分类记录，避免未经校验直接提交 |
| `unknown`、`interrupted` | 工具结果不确定或执行受到中断 | 检查 `session.uncertain` 和目标端记录 |
| `cancelled`、`revoked` | 执行取消或访问权失效 | 等待清理，禁止向失去权限的身份发布私密内容 |
| `timeout`、`failed`、`unavailable` | 期限、异常或模型不可用 | 对照失败阶段、累计费用、审批和写入状态 |
| `queue_full`、`rejected` | 团队容量不足或宿主拒绝决定 | 检查成员资格、业务版本和重试条件 |
| `busy`、`cycle`、`inactive` | 目标忙碌、请求指向等待中的祖先或委派已失效 | 核对成员恢复状态和正在等待的请求 |
| `tool_failed`、`blocked` | 仍有未解决的操作失败或负责人候选未通过验收 | 核对操作事实与业务拒绝原因，再决定后续协作 |

供应商还可通过 `Reply.finish` 提供其他终态。直接运行时，超时、外部任务取消、模型与业务异常可能在设置 `run.result` 后继续向外传播。取得会话失败等执行前错误可能没有结果。`SessionGroup.collect` 只将部分预期错误转换成成员级结果，意外错误仍会中止收集。失败后的下一步查 [`session.recovery`](../api/recovery.md)。

## 恢复过程中再次中断

1. `Checkpoint.load` 在验证数据后调用宿主的 `claim(scope, id)`。存储认领与本进程执行权分开。宿主应有独占记录、到期策略和已交回答复的可靠副本。
2. `AgentRun.resume` 比对本次定义、预算上限、身份、工具及受保护历史绑定。`Checkpoint._answers` 检查外部义务、额度及答复类型。上述检查拒绝时，尚未消费本地检查点。
3. `SessionState._claim` 复核会话代次、预留席位、未决写入和检查点对象身份，消费当前版本。`_start` 在任何可等待边界前恢复任务 ID、计量、写入事实和附有答复的 `Batch`，然后发出 `resumed`。每个运行仍有独立 ID。
4. [`_verify_history`](../../src/yawn_agent/agent.py#L452) 核对旧写入的权限、规范化参数和审批指纹。受保护交换中的读取也需重新核实当前许可。未结算调用重新预检。每一项在使用答复之前重做许可和审批判断。一个待办的答复只允许合并一次。
5. `Batch.remaining` 在预检前保留原提案，串行时按实际记账位置划分，发生并行空缺时按已开始的调用 ID 排除。`Batch.settle` 按提案顺序形成可回填前缀。已开始但不连续的读可能没有正文，写入始终串行。`_snapshot` 仅持久化已配对历史及必要的写入占位。禁止持久化待投影的外部原文。
6. `_park`、`_finish` 从当前事实生成下一版本。恢复间发生的写入、已接受的外部结果和已消耗预算不会随旧版本回滚。存储事务如未确认成功，先核对持久游标。撤权只留最少的写入依据，禁止恢复原上下文。
7. 会话只在正式接纳时纳入完成的交互。团队按席位接纳，未接纳草稿不能进入快照。宿主另行核实业务事务和最终交付。参见[故障矩阵](../releases/0.7.0rc5/interruptions.md)。

普通首轮中，尚无派发、待答项或认领事实的新提案若被控制信号抢先，可留给下一轮重新推理。已开始批次的暂停保留待执行项。实时纠偏可以舍弃过时的本地提案，不能据此消除已经交回的外部结果。持续权限变化应通过 `current`、`permit` 及撤权处理，不能依赖工具在目录中的显示状态。

手工恢复团队成员时，仍须核对 `ask_team` 的原绑定。原预留已结束，新执行没有委派权。旧后缀中的委派按序回填拒绝，后续请求只提供当前可用工具。详见[团队成员手工恢复](../api/recovery.md#团队成员手工恢复)。

## 取消与清理

1. `steer` 向本次运行的 `Inbox` 提交控制请求。同一控制复用回执。执行自身回调只能请求取消，后续外部请求仍可触发实际中断。
2. [当前工作者](../../src/yawn_agent/concurrency.py#L52) 接收一次中断。时限、撤席和同组异常共享清理路径，已在退出的工作只需等待。撤席先使该代次和预留失效，再通知工作者，旧任务无法向同名新席位提交。
3. [提前关闭流](../../src/yawn_agent/agent.py#L233) 会停止未完成的执行并继续消费剩余事件，允许阻塞在满队列上的生产者退出。父执行退出时，子执行即使遇到已满的队列，也能按序追加有限的收尾通知。流正常读完时先观察终止事件，再收到运行异常。宿主应使用 `async with` 管理流。
4. 中断已派发的写入后，先读 `session.uncertain` 并查询目标端。已撤权的会话丢弃私密历史。若 `recovery` 为 `discard`，释放旧引用后再检查，代次失效时会提示 `clear`。清空前必须先核实未知写入。

## 提交与中断不变量

- 成功推理不直接追加正式历史。最终复核期间收到补充输入时，运行可在余额允许的情况下继续推理，不得重复使用已消费的审批批次。
- 会话清空会改变代次，禁止旧运行重新提交。已产生的目标端副作用必须独立核实。
- 团队接受之前超时不提交该草稿。已接受之后失去可见权限时，答复可被隐藏，既有费用和业务接受记录仍有效。
- 运行结束时停止使用本轮临时回调。已分派的同步线程必须等到底层操作退出，清理时间可能超过逻辑时限。
- 平台确认送达后才调用 `await run.mark_delivered(result)`。框架核对原结果对象、完成原因、当前权限、会话绑定及代次，再更新本次运行中已处理的输入回执。

## 相关规范

[预算与事件](../api/runtime.md) · [工具执行](../api/tools.md) · [恢复协议](../api/recovery.md) · [团队提交](../api/team.md)

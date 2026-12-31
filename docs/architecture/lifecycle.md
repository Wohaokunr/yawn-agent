# 运行生命周期与状态约束

[项目文档](../README.md) / YawnAgent 0.7.0rc7

本规范说明 `AgentRun` 的执行顺序、状态变更和异常退出契约。下划线方法为实现定位信息，不属于宿主扩展接口。

## 标识与作用域

| 标识 | 作用域 | 变化条件 |
| --- | --- | --- |
| `scope` | 宿主身份及可见范围 | 由宿主绑定。恢复要求与原所有者匹配 |
| `task_id` | 一项框架任务 | 新任务生成，恢复时沿用 |
| `run_id` | 单次执行 | 每次构造运行对象重新生成 |
| `step.index` | 任务内的推理位置 | 从零计数。恢复工具后缀时继续使用原提案对应轮次 |
| `ToolCall.id` | 模型协议关联 | 配对工具提案与结果。已见 ID 用于拒绝重复提案标识 |
| `Pending.id` | 一次审批或外部交接 | 与提交答复的等待项对应 |
| `WriteReceipt.id` | 目标端操作 | 同一次派发在写前、写后及对账期间保持一致 |
| `Checkpoint.id` | 一个可接管的状态版本 | 重新暂停、核实未知结果或替换状态时产生新版本 |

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
    H->>S: session.run(message)
    S->>R: 创建并启动一次执行
    R->>S: 校验绑定并取得独占权
    loop 仍有推理或工具工作
        R->>R: 处理控制、检查余额、组装上下文
        R->>U: 排队后复核授权与共享额度
        R->>M: complete(request)
        M-->>R: Reply 或异常
        R->>U: 结算已知或未知用量
        alt 存在工具提案
            R->>B: 整批预检、逐项授权及审查
            break 需要审批
                R->>S: 保存待办与已结算前缀
                R-->>H: waiting，结束本次执行
            end
            B->>U: 认领工具额度
            B->>T: 执行已批准操作
            T-->>B: 工具结果
            B-->>R: 先结算写入凭据，再交回有序前缀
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

图中 `waiting` 是本次执行的返回边界。后续 `resume` 创建新的执行周期，先处理剩余工具后缀，再按需请求模型。直接调用 `AgentRun.run` 时，运行对象已由调用方创建。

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

保存回调或最后复核期间到达的纠正同样使旧的本地同意失效。若已有游标写入，宿主会收到新 ID 的替换保存。替换失败应先核实持久版本，禁止直接沿用旧同意。

## 成员的预留与接纳

```mermaid
sequenceDiagram
    participant H as 宿主
    participant T as Team.collect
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

## 执行阶段与内部方法

| 阶段 | 主要实现 | 进入条件及状态变化 |
| --- | --- | --- |
| 取得会话 | [`_claim`](../../src/yawn_agent/session.py#L216)、[`_start`](../../src/yawn_agent/agent.py#L789) | 检查单次使用、会话占用、绑定、代次和未决写入。恢复时消费旧检查点，恢复累计量和已见提案 |
| `prepare` | [`AgentRun._advance`](../../src/yawn_agent/agent.py#L918)、[`_context`](../../src/yawn_agent/agent.py#L463) | 检查控制和本任务余额，注入待处理输入，计算收尾条件与本轮上下文 |
| `queue`、`inference` | [`_request`、`_infer`](../../src/yawn_agent/agent.py#L517) | 进入共享计量区间后再次核对权限、额度与时限，调用前计入轮次，退出时结算真实用量 |
| `preflight` | [`AgentRun._process`](../../src/yawn_agent/agent.py#L1020)、[`Batch.prepare`](../../src/yawn_agent/batch.py#L95) | 审查本轮工具边界，解析整批提案并验证静态约束。预览到此结束 |
| `authorization` | [`Batch.execute`](../../src/yawn_agent/batch.py#L368)、[`Batch.resolve`](../../src/yawn_agent/batch.py#L462) | 复核许可、动态可用性、审批引用和已有操作。权限复核还可出现在模型返回后和最终提交前 |
| `waiting`、`persist` | [`_park`](../../src/yawn_agent/agent.py#L684)、[`_snapshot`](../../src/yawn_agent/agent.py#L725) | 配对已完成前缀，保存待办与累计状态。写入前后也可单独进入持久化阶段 |
| `execute`、`project` | [`Batch.dispatch`](../../src/yawn_agent/batch.py#L513)、[`record`](../../src/yawn_agent/batch.py#L652) | 认领额度、派发工具、更新写入凭据，再转换模型可见结果 |
| `replay` | [`_replay`](../../src/yawn_agent/agent.py#L659) | 按原始提案顺序回填已结算的输出前缀 |
| `validate` | [`Structured.parse`](../../src/yawn_agent/tools.py#L386) | 验证最终输出。允许纠错时只追加最近一次诊断并关闭工具 |
| `commit` | [`_commit`](../../src/yawn_agent/session.py#L291)、[`AgentSession.accept`](../../src/yawn_agent/session.py#L399) | 普通会话提交完整增量，团队保留候选记录等待接受，原生计划由宿主提交 |
| 退出 | [`_finish` 清理段](../../src/yawn_agent/agent.py#L1095) | 处理未核实写入、结束输入回执、释放会话占用、清理临时批次和读缓存、发布结束事件 |

`phase` 描述结果生成时的阶段。恢复位置由检查点确定。多个阶段可重复进入。诊断应同时使用结果、会话检查点和业务记录。

普通推理从 `_start` 取得执行权并同步接管任务，`_advance` 在限时范围处理模型决定。新工具提案和恢复后缀共用 `_process`，最终由 `AgentSession._publish` 提交。无论是否成功，`_finish` 在处理游标后归还执行权。模型请求和工具上下文的回调只在所属调用内有效。观察回调与主动控制分开，宿主提交、审批和持久化失败仍向调用者传播。

## 预算判定

对配置了累计 token 上限的正常模型回复，余额等于有效上限减去可核实的累计用量。本任务与共享账户都须满足下一步条件。

| 余额 | 接受合格最终回答 | 开始后续普通推理或工具流程 |
| --- | --- | --- |
| 正数 | 允许 | 仍需检查轮数、工具上限、时间与授权 |
| 零 | 允许 | 停止，原因为 `budget` |
| 负数 | 停止，保留真实超额 | 停止，原因为 `budget` |
| 未知 | 停止，原因为 `usage_missing` | 停止，原因为 `usage_missing` |

准备阶段的余额只代表当时状态。模型排队、线程排队、审批或回调期间，其他成员可能使用剩余额度，因此派发前需要复查。恢复和纠错沿用累计量。同一任务各次执行结果记录累计数，汇总时不得再次相加。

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

供应商还可通过 `Reply.finish` 提供其他终态。直接运行时，超时、外部任务取消、模型与业务异常可能在设置 `run.result` 后继续向外传播。取得会话失败等执行前错误可能没有结果。`Team.collect` 只将部分预期错误转换成成员级结果，意外错误仍会中止收集。

## 恢复过程中再次中断

1. `Checkpoint.load` 在验证数据后调用宿主的 `claim(scope, id)`。存储认领与本进程执行权分开。宿主应有独占记录、到期策略和已交回答复的可靠副本。
2. `AgentRun.resume` 比对本次定义、预算上限、身份、工具及受保护历史绑定。`Checkpoint._answers` 检查外部义务、额度及答复类型。上述检查拒绝时，尚未消费本地检查点。
3. `AgentSession._claim` 复核会话代次、预留席位、未决写入和检查点对象身份，消费当前版本。`_start` 在任何可等待边界前恢复任务 ID、计量、写入事实和附有答复的 `Batch`，然后发出 `resumed`。每个运行仍有独立 ID。
4. `_verify_writes` 核对旧写入的权限、规范化参数和审批指纹。受保护交换中的读取也需重新核实当前许可。未结算调用重新预检。每一项在使用答复之前重做许可和审批判断。一个待办的答复只允许合并一次。
5. `Batch.remaining` 在预检前保留原提案，串行时按实际记账位置划分，发生并行空缺时按已开始的调用 ID 排除。`Batch.settle` 按提案顺序形成可回填前缀。已开始但不连续的读可能没有正文，写入始终串行。`_snapshot` 仅持久化已配对历史及必要的写入占位。禁止持久化待投影的外部原文。
6. `_park`、`_finish` 从当前事实生成下一版本。恢复间发生的写入、已接受的外部结果和已消耗预算不会随旧版本回滚。存储事务如未确认成功，先核对持久游标。撤权只留最少的写入依据，禁止恢复原上下文。
7. 会话只在正式接纳时纳入完成的交互。团队按席位接纳，未接纳草稿不能进入快照。宿主另行核实业务事务和最终交付。参见[故障矩阵](../releases/0.7.0rc5/interruptions.md)。

普通首轮中，尚无派发、待答项或认领事实的新提案若被控制信号抢先，可留给下一轮重新推理。已开始批次的暂停保留待执行项。实时纠偏可以舍弃过时的本地提案，不能据此消除已经交回的外部结果。持续权限变化应通过 `current`、`permit` 及撤权处理，不能依赖工具在目录中的显示状态。

## 提交与中断不变量

- 成功推理不直接追加正式历史。最终复核期间收到补充输入时，运行可在余额允许的情况下继续推理，不得重复使用已消费的审批批次。
- 会话清空会改变代次，禁止旧运行重新提交。已产生的目标端副作用必须独立核实。
- 团队接受之前超时不提交该草稿。已接受之后失去可见权限时，答复可被隐藏，既有费用和业务接受记录仍有效。
- 运行结束时停止使用本轮临时回调。已分派的同步线程必须等到底层操作退出，清理时间可能超过逻辑时限。

## 相关规范

[预算与事件](../api/runtime.md) · [工具执行](../api/tools.md) · [恢复协议](../api/recovery.md) · [团队提交](../api/team.md)

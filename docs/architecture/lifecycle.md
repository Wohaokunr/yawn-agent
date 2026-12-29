# 运行生命周期与状态约束

[项目文档](../README.md) / YawnAgent 0.7.0rc4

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
    participant M as Model
    participant T as Tool
    H->>S: session.run(message)
    S->>R: 创建并启动一次执行
    R->>S: 校验绑定并取得独占权
    loop 仍有推理或工具工作
        R->>R: 处理控制、检查余额、组装上下文
        R->>R: 排队后复核授权与共享额度
        R->>M: complete(request)
        M-->>R: Reply 或异常
        R->>R: 结算当次用量
        alt 存在工具提案
            R->>R: 整批预检、逐项授权及审查
            break 需要审批
                R->>S: 保存待办与已结算前缀
                R-->>H: waiting，结束本次执行
            end
            R->>T: 执行已批准操作
            T-->>R: 工具结果
            R->>R: 记录写入状态并按序回填
        else 最终文本
            R->>R: 输出校验及最终授权
        end
    end
    opt 已获得可接受答案
        R->>S: 正式提交或暂存团队草稿
        R-->>H: 返回结果
    end
```

图中 `waiting` 是本次执行的返回边界。后续 `resume` 创建新的执行周期，先处理剩余工具后缀，再按需请求模型。直接调用 `AgentRun.run` 时，运行对象已由调用方创建。

## 执行阶段与内部方法

| 阶段 | 主要实现 | 进入条件及状态变化 |
| --- | --- | --- |
| 取得会话 | [`_claim`](../../src/yawn_agent/session.py#L318)、[`_start`](../../src/yawn_agent/agent.py#L1585) | 检查单次使用、会话占用、绑定、代次和未决写入。恢复时消费旧检查点，恢复累计量和已见提案 |
| `prepare` | [`_run`](../../src/yawn_agent/agent.py#L807)、[`_context`](../../src/yawn_agent/agent.py#L975) | 检查控制和本任务余额，注入待处理输入，计算收尾条件与本轮上下文 |
| `queue`、`inference` | [`_request`、`_infer`](../../src/yawn_agent/agent.py#L709) | 进入共享计量区间后再次核对权限、额度与时限，调用前计入轮次，退出时结算真实用量 |
| `preflight` | [`_tools_reply`](../../src/yawn_agent/agent.py#L930)、[`_prepare`](../../src/yawn_agent/agent.py#L1312) | 审查本轮工具边界，解析整批提案并验证静态约束。预览到此结束 |
| `authorization` | [`_execute`](../../src/yawn_agent/agent.py#L1448)、[`_reviewed_call`](../../src/yawn_agent/agent.py#L1386) | 复核许可、动态可用性、审批引用和已有操作。权限复核还可出现在模型返回后和最终提交前 |
| `waiting`、`persist` | [`_park`](../../src/yawn_agent/agent.py#L567)、[`_snapshot`](../../src/yawn_agent/agent.py#L517) | 配对已完成前缀，保存待办与累计状态。写入前后也可单独进入持久化阶段 |
| `execute`、`project` | [`_dispatch`](../../src/yawn_agent/agent.py#L1146)、[`_settle_write`](../../src/yawn_agent/agent.py#L1263) | 认领额度、派发工具、更新写入凭据，再转换模型可见结果 |
| `replay` | [`_replay`](../../src/yawn_agent/agent.py#L1092) | 按原始提案顺序回填已结算的输出前缀 |
| `validate` | [`Structured.parse`](../../src/yawn_agent/tools.py#L352) | 验证最终输出。允许纠错时只追加最近一次诊断并关闭工具 |
| `commit` | [`_commit`](../../src/yawn_agent/session.py#L337)、[`_accept`](../../src/yawn_agent/team.py#L269) | 普通会话提交完整增量，团队保留候选记录等待接受，原生计划由宿主提交 |
| 退出 | [`_start` 清理段](../../src/yawn_agent/agent.py#L1695) | 处理未核实写入、结束输入回执、释放会话占用、清理临时批次和读缓存、发布结束事件 |

`phase` 描述结果生成时的阶段。恢复位置由检查点确定。多个阶段可重复进入。诊断应同时使用结果、会话检查点和业务记录。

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

## 提交与中断不变量

- 成功推理不直接追加正式历史。最终复核期间收到补充输入时，运行可在余额允许的情况下继续推理，不得重复使用已消费的审批批次。
- 会话清空会改变代次，禁止旧运行重新提交。已产生的目标端副作用必须独立核实。
- 团队接受之前超时不提交该草稿。已接受之后失去可见权限时，答复可被隐藏，既有费用和业务接受记录仍有效。
- 运行结束时停止使用本轮临时回调。已分派的同步线程必须等到底层操作退出，清理时间可能超过逻辑时限。

## 相关规范

[预算与事件](../api/runtime.md) · [工具执行](../api/tools.md) · [恢复协议](../api/recovery.md) · [团队提交](../api/team.md)

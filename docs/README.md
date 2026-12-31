# YawnAgent 中文项目文档

**本地候选** `0.7.0rc9`　　**公开预发布版** [`0.7.0rc7`](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7)　　**Python**　`>=3.10, <4`　　**核心运行依赖**　标准库

YawnAgent 为异步 Python 应用提供模型调用、工具执行、会话记忆、审批恢复和多成员协作能力。应用通过模型协议连接推理实现，并负责业务身份、持久化和最终交付。

先运行[第一次对话](guide/README.md#第一次对话)。多个输入按需求选[独立并发](guide/README.md#独立并发)、[显式收集](guide/README.md#多成员协作)或[自主协作](guide/README.md#第一支团队)。核心 wheel 已包含团队接口，配套示例位于仓库的 `examples/` 目录。

## 使用与设计

| 文档 | 范围 |
| --- | --- |
| [小镇实验](guide/town.md) | 无负责人模拟、观察与结算、录制重放及对照实验 |
| [使用指南](guide/README.md) | 安装、基础用法、可运行示例、模型接入和故障排查 |
| [系统架构](architecture/overview.md) | 组件关系、模块职责、设计目标、对象所有权与系统边界 |
| [运行生命周期](architecture/lifecycle.md) | 执行时序、方法调用、状态转换、预算判定、失败与提交语义 |
| [API 参考与符号索引](api/README.md) | 构造签名、参数类型、对象属性、方法、返回值、异常和副作用 |
| [版本迁移](releases/0.7.0rc9/migration.md) | 从 rc7 或 rc8 升级至 rc9 的行为与接口变化 |

rc5 的[工程验收](releases/0.7.0rc5/review.md)、[故障注入矩阵](releases/0.7.0rc5/interruptions.md)、[执行成本](performance/performance-rc5.md)和[恢复设计研究](research/recovery-rc5.md)分别记录结论、验证边界、原始样本及来源。

## API 分类

| 领域 | 主要接口 |
| --- | --- |
| [定义与会话](api/core.md) | `Agent`、`AgentSession`、`AgentRun`、`SessionState` |
| [模型与类型](api/model.md) | `Model`、`ModelRequest`、`Message`、`Reply`、`Structured` |
| [预算、结果与事件](api/runtime.md) | `Budget`、`SharedBudget`、`AgentRound`、`AgentResult`、`Event`、`Receipt` |
| [工具执行](api/tools.md) | `tool`、`Tool`、`Invocation`、`ToolContext`、`ToolOutput`、`ReadCache` |
| [上下文与存储](api/context.md) | `ContextWindow`、`Results`、`anchored_window`、`compact_tools` |
| [审批与恢复](api/recovery.md) | `Wait`、`Pending`、`WriteReceipt`、`Checkpoint` |
| [协作与并发](api/team.md) | `WorkerPool`、`SessionGroup`、`Team`、`TeamSession`、`ready_tasks`、`run_team` |
| [宿主扩展](api/host.md) | `RunPlan`、原生消息回填、参数解析与规范化 |

## 可选集成

| 组件 | 适用范围 |
| --- | --- |
| [yawn-agent-inference](../integrations/yawn-agent-inference/README.md) | 仓内适配器提供 `openai_model`，连接 `yawn-inference 0.1.15`，支持模型请求、流、计量与原生协议 |
| [yawn-agent-mcp](../integrations/yawn-agent-mcp/README.md) | 可选的本地标准输入输出工具客户端 |

## 工程资料

- [版本档案](releases/README.md) · [变更日志](../CHANGELOG.md)
- [性能测量及原始样本](performance/README.md) · [框架研究](research/frameworks.md)
- [公开导出](../src/yawn_agent/__init__.py) · [示例程序](../examples) · [回归测试](../tests) · [项目首页](../README.md)

当前接口以本版本公开导出与 API 参考为准。版本档案保留当时的实现、数据和迁移背景，其中的源码行号、外部工作区路径及实验环境按原报告解释。

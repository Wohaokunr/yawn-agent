# 先用哪些接口

第一次写程序只需从 `yawn_agent` 导入 `Agent` 和 `tool`，从 `yawn_inference` 导入 `Route`。常规任务统一用 `run`，聊天在 `session()` 上继续 `run`。`turn` 只创建一次性控制句柄。只调用提供方时才直接使用 `complete`。

以下逐组核对了重构前两个库和独立适配器的 `__all__`。同一行中的每个符号具有相同的迁移决定。应用不需要一次导入整行。

## 核心包

`yawn_agent` 的 [56 个导出](../../src/yawn_agent/__init__.py)全部保留原位置。移动既有类型会打断自有工具、持久化及宿主的类型导入。按使用频率组织文档，精确签名见[索引](README.md)。

| 层次 | 导出 | 保留理由 |
| --- | --- | --- |
| 日常 | `Agent`、`tool` | 定义任务及其可用函数 |
| 日常 | `AgentSession`、`AgentResult` | 直接返回给应用，便于标注会话、检查结果 |
| 应用 | `Budget`、`SharedBudget` | 单次限制和同一账户的跨任务计量有不同生命周期 |
| 应用 | `Team`、`TeamSession`、`SessionGroup`、`Simulation` | 分别负责委派、连续团队任务、宿主收集和离散世界 |
| 应用 | `Structured`、`ToolOutput`、`Message`、`Media` | 输出验证、工具业务状态和多模态输入 |
| 应用 | `Wait`、`Pending`、`Checkpoint`、`WriteReceipt` | 审批、等待项、保存和写入对账各有独立数据合同 |
| 应用 | `ToolContext`、`ToolLimits`、`ReadCache`、`Results` | 执行上下文、限额、可控读复用、大结果引用 |
| 应用 | `AgentRun`、`Event`、`Receipt`、`WorkerPool` | 单次控制、观测、确认和批量工作 |
| 应用 | `ContextWindow`、`ContextOverflow`、`anchored_window`、`compact_tools` | 保留上下文策略、溢出处理和工具结果投影 |
| 扩展 | `Model`、`ModelRequest`、`Reply`、`ModelError`、`ToolSpec`、`ToolCall` | 自定义模型的请求、响应和失败合同 |
| 扩展 | `SessionState`、`AgentRound`、`RunPlan` | 宿主接管状态、每轮输入及自有协议执行 |
| 扩展 | `Tool`、`Invocation`、`CallCheck`、`WriteLedger`、`WriteInProgress` | 显式注册、预检和外部执行的幂等边界 |
| 扩展 | `Window`、`clip_message` | 自定义窗口和消息截断策略 |
| 扩展 | `ArgumentError`、`call_key`、`decode_arguments`、`parse_arguments`、`normalize_arguments`、`unique_json_fields` | 自有执行器需要区分解码、规范化、去重和具体错误 |
| 扩展 | `ready_tasks`、`run_team`、`run_blocking`、`cancel_and_join` | 既有宿主使用通用任务调度与收尾。`run_team` 是限时工作调度，模型委派用 `Team.run` |

## 独立推理包

`yawn_inference` 原 25 个名字都保留，新增 `complete` 后共 26 个。它不依赖 Agent。

| 层次 | 导出 | 保留理由 |
| --- | --- | --- |
| 日常 | `Route`、`complete`、`Completion` | 不可变路由、一次请求、一次结果 |
| 应用 | `Request`、`Client`、`InferenceError`、`Invocation` | 原生选项、复用连接、分类错误、模型提出的工具调用 |
| 应用 | `Delta`、`collect_stream`、`StreamCollector`、`RequestQueue` | 逐块读取、自动聚合、手动处理和容量控制 |
| 扩展 | `Endpoint`、`Transport`、`ClientPool`、`new_client`、`ProviderUnavailableError` | 借用 SDK、替代传输、管理多租户连接及初始化失败 |
| 扩展 | `ModelCapabilities`、`model_capabilities`、`classify_llm_error` | 能力识别、协议选择和宿主自己的重试决策 |
| 扩展 | `assistant_payload`、`message_result`、`request_params`、`request_completion`、`response_deltas` | 已有原生消息或 SDK 的桥接点，保留以免宿主复制协议实现 |
| 扩展 | `usage_tokens`、`combine_usage` | 单次报告和跨尝试合并的语义不同 |

两个包的 `Invocation` 对应不同阶段。推理库提供模型给出的原始提议，Agent 提供经执行流程处理的调用上下文。在同时接入的宿主中使用模块限定名。

## 原适配包

原 9 个导出中，8 个扩展点移至 [`yawn_agent.integrations.inference`](inference.md)，1 个重复工厂删除。无旧包转发层。

| 层次 | 旧导出 | 迁移 |
| --- | --- | --- |
| 扩展 | `InferenceModel` | 注入宿主自己的 Client 或 Endpoint |
| 扩展 | `translate`、`reply`、`provider_reply` | 请求、标准完成对象及外部原生消息的转换 |
| 扩展 | `assistant_message`、`replay_batch` | 原生历史回填，保留私有续接和调用配对 |
| 扩展 | `UsageFields`、`usage_fields` | 计量字段的类型与提取函数 |
| 删除 | `openai_model` | `Agent(model=route)` 已承担自动绑定和收尾 |

`Models`、`check_model`、单轮执行辅助函数和协议分支是内部实现，不加入顶层入口。应用只依赖以上公开接口。

# 官方推理集成

安装 `yawn-agent[inference]` 后即可使用 `Agent(model=route)`、`Team(..., model=route)` 与 `Simulation(..., model=route)`。已有服务端客户端或原生消息时，再从 `yawn_agent.integrations.inference` 导入下表所需项。[实现](../../src/yawn_agent/integrations/inference.py)只负责两套对象间的转换，SDK、协议和连接在 YawnInference 内。

## 注入与转换

| 名称及参数 | 返回与约束 |
| --- | --- |
| `InferenceModel(client, route="default", streaming=False, include_reasoning=False)` | 冻结的模型对象。`client` 为外部 `Client` 或单次借用的 `Endpoint`。这里的 `route` 是 Client 路由名。宿主控制生命周期 |
| `await model.complete(request)` | 接受 `ModelRequest` 或原生 `Request`，返回 `Reply`。模型请求带 `on_text` 或显式开启 `streaming` 时走同一条流式收集路径 |
| `translate(request, *, include_reasoning=False)` | 将 `ModelRequest` 转为 `Request`，传递本轮工具、消息、权限检查、最大输出、余额和输入预留。流回调由模型调用传给收集器 |
| `reply(value, *, attempts=None)` | 从 `Completion` 获取 `Reply`，保留工具、结束状态、用量和续接 |
| `provider_reply(message, finish=None, *, usage=None)` | 接收 `Reply`、`Completion` 或外部消息。已有回复直接复用，外部消息按提供方规则解码 |
| `assistant_message(reply, *, include_reasoning=False)` | 生成一条原生 assistant 消息，校验结束状态和本轮工具 ID |
| `replay_batch(messages, reply, outputs, *, include_reasoning=False)` | `outputs` 是按工具顺序排列的字符串元组。校验整批后原地追加回复及配对结果。返回 `None` |
| `usage_fields(usage, *, attempts=None)` 与 `UsageFields` | 返回 TypedDict，字段为 `attempts`、`tokens`、`reported_tokens`、`input_tokens`、`output_tokens`。未知精确值为 `None`，下界可为 0 |

## 行为边界

- 自动绑定的范围见[生命周期](../architecture/lifecycle.md)。外部模型不被自动关闭。不要把单个带可变诊断的 `Endpoint` 分给多个并发任务。
- 图片、文件和音频只允许放在用户消息。图片使用 URL，文件使用已授权的文件 ID，Chat 音频使用数据及 `wav` 或 `mp3` 格式。Route 必须允许请求所需模态。Responses 输入不接受音频。协议转换、指定工具和采样选项以[推理库说明](https://github.com/Wohaokunr/yawn-inference)为准。
- 当前请求只转换已选中的工具。每次构建新的提供方字典，防止前一个请求修改下一次的 Schema。`include_reasoning` 默认关闭。私有续接只能在原身份、模型及协议范围内使用，日志和持久化数据不得包含私有请求或凭据。
- 在发送前重复检查授权。每次实际传输前记录一次尝试，并保留原 `on_attempt` 观察器。预算总量 100、预留输入 30、最大输出 80 时，发送上限为 70。重试扣除先前消耗，已发请求缺失用量时不能按零放行。
- `budget`、`usage_missing` 作为结束原因返回，其他分类推理错误转为带计量的 `ModelError`。借用 Endpoint 时宿主继续处理原始 SDK 错误，超时按模型超时映射。上层 `on_text` 的异常原样交还调用者。预览发出后不自动重试，部分工具参数不能执行。

[迁移清单](../releases/migration-rc10.md) · [宿主执行计划](host.md) · [核心模型协议](model.md)

# 原生宿主接入与扩展接口

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc9

原生计划适用于已有消息类型、工具协议、业务审批或交付事务的宿主。仅替换推理客户端时实现 [Model](model.md#model) 即可。需要由框架管理历史与检查点时使用标准会话。

## RunPlan

[源码](../../src/yawn_agent/batch.py#L760)

```text
RunPlan(
    *,
    complete: Callable[[AgentRound], Awaitable[Reply | None]],
    budget: Budget = Budget(),
    execute: Callable[[Invocation], Awaitable[ToolOutput]] | None = None,
    replay: Callable[[Reply, tuple[str, ...]], Awaitable[int | None] | None] | None = None,
    preflight: Callable[[Invocation], bool | ToolOutput | dict[str, object]] | None = None,
    repair: Callable[[ToolCall, str], str] | None = None,
    final_tools: frozenset[str] = frozenset(),
    control_tools: frozenset[str] = frozenset(),
)
```

全部构造参数为关键字参数。将定义传给 `AgentRun(plan, ...)`，执行 `await run.run()`。计划自行持有输入，不允许另传新消息或使用非空会话历史。

| 回调或配置 | 调用时机与约束 |
| --- | --- |
| `complete(step)` | 异步构造本轮原生输入并执行模型请求，返回 `Reply` 或 `None`。空值表示不可用。已产生费用的失败应保留计量 |
| `budget` | 任务上限。宿主保存累计消耗的任务可通过 `Budget.remaining` 计算本次剩余额度 |
| `preflight(item)` | 同步纯预检，接收已解析的 `Invocation`。不得派发工具、写库或修改输入参数 |
| `execute(item)` | 异步执行通过预检及实时许可的单个提案，返回 `ToolOutput`。宿主负责业务幂等与外部结果核实 |
| `replay(reply, outputs)` | 将已结算前缀按原顺序回填至原生上下文。同步实现返回 `None`，异步实现可在完成结算后返回新的绝对轮数上限 |
| `repair(call, reason)` | 同步生成可安全暴露给模型的纠错文字。不得回显敏感参数和内部异常 |
| `final_tools` | 收尾轮允许的工具名称。该轮存在不允许的提案时整批不会正常派发 |
| `control_tools` | 用于区分业务工具和控制操作，使原生计划可以在普通调用额度不足时返回受控反馈，仍受其他资源限制 |

`execute` 和 `replay` 必须成对配置。启用执行须提供 `preflight`。使用 `control_tools` 须提供 `repair`。违反组合约束时构造器抛出 `ValueError`。

### 预检返回值

| 返回值 | 结果 |
| --- | --- |
| `True` | 接受已解析参数 |
| `dict` | 接受规范化参数，替换本次 `Invocation.arguments`，原始字典仍在 `raw_arguments` |
| `False` | 参数无效，正式执行拒绝整批 |
| `ToolOutput` | 为此位置提供拒绝或修复结果，跳过该项真实派发，其余有效项仍可按序处理 |

静态检查先于同批内任何真实执行。批内后一个动作不得依赖尚未结算的前一个动作。`step.settled_tools` 只包含较早已经成功执行并回填的工具名，不能证明新提案已被看见或外部业务已接受。

### 回填与提交

若只有部分提案完成，`replay` 收到的 `reply.tool_calls` 已裁至与 `outputs` 对应的前缀，原私有续接状态被移除。没有已完成输出时不调用回填。异步回填的可选整数须为正数，只有高于当前上限时才扩展本地轮数，不能扩展共享账户。需要收紧授权时应通过实时检查处理。

原生计划自行处理审批和事务，不能在 `AgentRun` 上另绑标准 `review` 或 `persist`。`steer` 仅支持取消和撤权。正常文本结束后 `AgentResult.committed` 不代表原生宿主的提交状态。宿主必须保存自己的进度、交付和重试记录。

### 推理适配器

配套的 `yawn-agent-inference` 通过 `InferenceModel` 适配标准请求或原生 `yawn_inference.Request`。原生请求由宿主构建时需显式传递以下信息。

| 原生请求字段 | 来源 |
| --- | --- |
| `current` | `step.current`，在排队和重试后重新检查 |
| `token_budget` | `step.remaining_tokens`，限制任务余额 |
| `max_tokens` | `step.max_output_tokens`，限制单次输出 |
| `input_reserve` | 宿主可可靠估算的输入成本 |
| 工具目录及消息 | 当前授权和轮次控制下的原生视图 |

配套 `replay_batch` 校验提案和结果数量后追加助手与工具消息。宿主使用 `compact_tools` 压缩历史时传入 `on_compact=step.forget_reads`，使受影响的读记录失效。接口定义见[适配器源码](../../integrations/yawn-agent-inference/src/yawn_agent_inference/__init__.py)。

## 参数解析与规范化

## unique_json_fields

[源码](../../src/yawn_agent/tools.py#L312)

```text
unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]
```

用于 `json.loads` 的 `object_pairs_hook`，将键值对转换为字典，重复字段抛出 `ValueError`，对嵌套对象同样生效。

## parse_arguments

[源码](../../src/yawn_agent/tools.py#L328)

```text
parse_arguments(raw: str) -> dict[str, object]
```

严格解析 JSON 对象。拒绝重复键、非有限数和非对象根值。保留解析异常，调用方可区分 `ValueError`、`TypeError` 和过深嵌套导致的 `RecursionError`。

## decode_arguments

[源码](../../src/yawn_agent/tools.py#L413)

```text
decode_arguments(raw: str) -> dict[str, object] | None
```

采用与 `parse_arguments` 相同的解析约束，将上述解析失败转换为 `None`。空对象是有效参数，应显式判断空值。

## normalize_arguments

[源码](../../src/yawn_agent/schema.py#L179)

```text
normalize_arguments(
    name: str,
    properties: dict[str, Any],
    required: Sequence[str],
    args: object,
    *,
    convert: Scalar,
) -> dict[str, Any]
```

按宿主标量约定规范化原生工具参数。`properties` 为字段模式，`required` 为必填字段，`args` 为输入对象。`Scalar` 表示 `Callable[[Any, dict[str, Any], str], Any]`，按值、字段模式和字段路径接收参数，返回转换后的标量。

已声明对象默认拒绝额外字段，显式 `null` 的已声明属性按省略处理，随后检查必填项。校验失败可抛出 `ArgumentError`。标准 `Tool.normalize` 则依据声明的可空类型和默认值处理，接入时须明确两者的空值策略。

## 验证依据

[原生计划测试](../../tests/test_plans.py) · [适配器说明](../../integrations/yawn-agent-inference/README.md) · [原生窗口与工具压缩](context.md)

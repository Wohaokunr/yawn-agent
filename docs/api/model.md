# 模型协议与结构化输出

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc7

本规范定义核心与模型实现之间的消息格式、工具提案、用量上报及结构化结果校验。核心包不依赖供应商 SDK。

## Model

[源码](../../src/yawn_agent/model.py#L93)

结构化子类型协议 `typing.Protocol`。实现以下异步方法即可作为 `Agent.model` 使用。实例可由多个会话共享，实现方须隔离各请求的消息、授权回调和续接状态。

### Model.complete

```text
async Model.complete(request: ModelRequest) -> Reply
```

接收一份当前轮的模型请求并返回完整回复。实现方负责按顺序转换消息、传递本轮工具目录和输出上限、关闭流及汇总重试用量。排队或重试后应在发送请求前复核 `request.current`。无法完成时可抛出带计量信息的 `ModelError`。

## ModelRequest

[源码](../../src/yawn_agent/model.py#L66)

```text
ModelRequest(
    messages: tuple[Message, ...],
    tools: tuple[ToolSpec, ...] = (),
    remaining_tokens: int | None = None,
    on_text: Callable[[str], Awaitable[None]] | None = None,
    current: Callable[[], Awaitable[bool]] | None = None,
    max_output_tokens: int | None = None,
    input_reserve: int = 0,
)
```

| 属性 | 含义 |
| --- | --- |
| `messages` | 有序消息。一般依次为固定指令、输出约束、历史、当前输入与工具交换、动态资料、纠错提示 |
| `tools` | 仅当前轮允许提供的工具规格。空元组表示这轮不提供工具 |
| `remaining_tokens` | 可继续消耗的任务总余额。未配置总量限制时为 `None` |
| `max_output_tokens` | 本轮输出上限，已考虑可用余额和输入预留 |
| `input_reserve` | 预计输入成本。该值用于限制可请求的输出量，实际仍以服务返回的计量结算 |
| `on_text` | 可选异步回调，每次传递增量正文。最终 `Reply.content` 仍须包含完整内容 |
| `current` | 可选异步授权回调。返回假值时停止向供应商提交。回调仅在当次请求期间有效 |

## Message

[源码](../../src/yawn_agent/model.py#L26)

```text
Message(
    role: Literal['system', 'developer', 'user', 'assistant', 'tool'],
    text: str,
    media: tuple[Media, ...] = (),
    calls: tuple[ToolCall, ...] = (),
    call_id: str = '',
    continuation: object = None,
)
```

`role` 为 `system`、`developer`、`user`、`assistant` 或 `tool`。`text` 保存正文，`media` 保存附件引用。带提案的助手消息使用 `calls`，紧随的每条工具消息使用 `call_id` 对应其中一项。`continuation` 仅用于保持供应商私有续接状态。改变先前上下文后不可继续复用失去原前缀的状态。

默认提交移除私有续接对象。持久快照不会序列化这些对象。应用应对消息角色和来源进行鉴别，禁止将用户提供的任意角色直接提升为可信指令。

## Media

[源码](../../src/yawn_agent/model.py#L12)

```text
Media(kind: Literal['image', 'audio', 'file'], source: str, format: str = '')
```

`kind` 区分图片、音频、文件，`source` 为来源，`format` 为可选格式说明。核心仅传递引用，模态支持、内容读取和访问控制由模型端口及宿主决定。

## ToolSpec

[源码](../../src/yawn_agent/model.py#L44)

```text
ToolSpec(name: str, description: str, parameters: Mapping[str, object])
```

定义工具协议元数据。`name` 和 `description` 是模型可见名称与描述。空白名称抛出 `ValueError`。构造时将 `parameters` 序列化为 JSON，拒绝非有限数或不可编码对象。可执行的参数模式在绑定 [Tool](tools.md#tool) 时进一步检查。

### ToolSpec.parameters

只读属性，类型为 `dict[str, object]`。每次访问重新解码参数模式，修改返回的字典不会改变原定义。

## ToolCall

[源码](../../src/yawn_agent/model.py#L19)

```text
ToolCall(id: str, name: str, arguments: str)
```

`id` 为模型调用关联标识，`name` 为工具名，`arguments` 为原始 JSON 对象字符串。批次接收时检查 ID 唯一性及格式 `[a-zA-Z0-9_-]{1,128}`，检查名称非空、参数类型和长度。模型调用 ID 不能替代业务任务 ID、审批 ID 或目标端操作 ID。

## Reply

[源码](../../src/yawn_agent/model.py#L81)

```text
Reply(
    content: str = '',
    tool_calls: tuple[ToolCall, ...] = (),
    finish: str = 'stop',
    tokens: int | None = None,
    continuation: object = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    attempts: int | None = None,
    *,
    reported_tokens: int = 0,
)
```

`content` 保存完整正文，`tool_calls` 保存有序提案，`continuation` 用于当前协议回放。`tokens`、`input_tokens`、`output_tokens` 和 `attempts` 分别为本次端口调用的总量、输入量、输出量和传输尝试次数，含实际发生的重试。缺失计量保留 `None`。仅关键字参数 `reported_tokens` 用于总量缺失时的已报告部分。整轮完整时只结算 `tokens`，不会叠加下界。只接受非负整数作为有效计量。

适配器 0.7.0rc4 使用 yawn-inference 0.1.15。明确未发送的路由失败可计零，已发送但未获报告的尝试保留未知量。总量限额下不得以缺报为零重试。无总量限额时若服务明确拒绝协议选项，回退会记录尝试次数，拒绝请求是否收费须核对供应商账单。详见[适配契约](../../integrations/yawn-agent-inference/README.md)。

| `finish` 与内容 | 执行行为 |
| --- | --- |
| `stop` 且无提案 | 去除正文首尾空白，检查空回复、重新生成条件与输出约束 |
| `stop`、`tool_calls`、`function_call` 且存在提案 | 在预算允许时进入工具预检。提案优先于前置正文 |
| `tool_calls` 或 `function_call` 且无提案 | 返回 `invalid_calls` |
| 其他终态 | 将完成原因传递给运行结果，不执行残留提案 |

## ModelError

[源码](../../src/yawn_agent/model.py#L97)

```text
ModelError(
    reason: str = '',
    *,
    tokens: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    attempts: int | None = None,
    reported_tokens: int = 0,
)
```

模型端口异常，继承 `Exception`。原因通过 `str(exc)` 读取，另有五个同名计量属性，`reported_tokens` 与 `Reply` 的口径相同。调用失败也会进入计量结算。`ModelError("revoked")` 在推理路径转为撤权处理。其余异常通常向调用方传播。异常正文应使用可公开的稳定分类码。

## Structured

[源码](../../src/yawn_agent/tools.py#L354)

```text
Structured(
    result: type[T],
    validate: Callable[[T], bool | str] | None = None,
    repairs: int = 1,
    *,
    rules: Mapping[str, tuple[str, str]] = {},
)
```

定义结果类型和业务校验，类型参数 `T` 对应可信 dataclass。`result` 是目标类，`validate` 为同步校验函数，`repairs` 为非负纠错次数，`rules` 为规则键到字段路径、静态提示的映射。`instructions: str` 是注册时生成的模型输出约束。

| 校验结果 | 处理 |
| --- | --- |
| 明确返回 `True` | 返回构造后的类型实例 |
| 返回已注册规则键 | 反馈该键对应的字段路径与提示 |
| 返回 `False`、未知键或其他值 | 反馈通用校验失败 |
| 构造或业务校验抛出 `TypeError`、`ValueError`、`OverflowError` | 转换为通用校验错误，其他异常可向外传播 |

规则键为小写字母开头的标识符，最长 48 字符。路径以 `$` 开头，支持字段与数组下标。提示需为 1 至 256 个可打印字符。非法规则或纠错次数抛出 `ValueError`。提示内容由宿主维护，不能包含未授权业务数据。

### 类型支持

| 声明 | 绑定规则 |
| --- | --- |
| `str`、`bool`、`int`、`float` | 对应字符串、布尔、整数、数值。布尔值不能冒充整数 |
| `Literal`、`Enum` | 候选项必须为相同标量类型 |
| `list[T]`、可空类型 | 递归绑定元素，联合类型只支持一个实际类型与 `None` 的组合 |
| `Annotated[T, description]` | 支持一个字符串说明 |
| dataclass | 非递归，构造器参数须对应参与初始化的字段。支持静态默认值和 `default_factory=list`，其他工厂字段要求显式输入 |

构造完成后复核字段，拒绝构造器对已校验值的改写。静态类型模式和解码函数最多缓存 64 个类型，业务校验函数按本次约束绑定。

### Structured.parse

```text
Structured.parse(text: str) -> T
```

同步执行 JSON 解析、模式检查、类型构造及业务校验。成功返回 `T`，约束错误抛出 `ArgumentError`。该方法本身不会发起模型调用。由运行循环负责纠错，重试仍受原任务预算约束，工具保持关闭。失败草稿不作为正式助手消息提交。

## ArgumentError

[源码](../../src/yawn_agent/schema.py#L90)

```text
ArgumentError(
    field: str,
    rule: str,
    expected: Any,
    *,
    length: int | None = None,
    hint: str = '',
)
```

继承 `ValueError`。`field` 标识路径，`rule` 标识失败规则，`expected` 为预期约束，`length` 为可用的长度信息，`hint` 为安全提示。结构化输出路径会隐藏部分预期值及构造细节。宿主不得把原始参数或底层异常直接转发给模型。

## 实现与验证

[类型绑定](../../src/yawn_agent/typed.py) · [模式校验](../../src/yawn_agent/schema.py) · [输出纠错](../../tests/test_output.py) · [静态类型用例](../../tests/typing_output.py) · [推理适配器](../../integrations/yawn-agent-inference/README.md)

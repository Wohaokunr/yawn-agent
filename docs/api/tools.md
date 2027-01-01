# 工具声明、派发与结果处理

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc10

工具子系统将模型提案转换为已校验的调用，执行宿主提供的函数并按提案顺序回填。批次预检、运行时许可、用户审批、外部操作是相互独立的步骤。批次内已发生的外部写入不会因后续工具失败而回滚。

## tool 函数

[源码](../../src/yawn_agent/tools.py#L207)

```text
tool(
    function: Callable[..., object] | None = None,
    *,
    group: str = '',
    version: str | None = None,
    writes: bool = False,
    parallel_safe: bool = False,
    discoverable: bool = True,
    confirm: Callable[[Invocation], Wait] | None = None,
    thread_limit: int | None = None,
) -> Tool | Callable[[Callable[..., object]], Tool]
```

将可信同步或异步函数绑定为 `Tool`。默认配置可使用 `@tool`。有配置时可用 `@tool(writes=True, version="1")`。提供函数时直接返回 `Tool`，省略函数时返回装饰器。装饰后名称指向工具对象。需要保留业务函数时另用 `definition = tool(fn, ...)`，原函数不变。函数名和说明文档分别生成工具名称和描述。

| 参数 | 契约 |
| --- | --- |
| `function` | 仅支持可按名称传入的参数，要求有可绑定的类型标注。不可变默认值在预检时补全 |
| `group`、`discoverable` | 可选分组和发现开关。隐藏元数据不能代替授权 |
| `version` | 跨进程恢复所需的稳定绑定版本。未提供时同名工具重新注册会产生新绑定 |
| `writes` | 声明有外部副作用，采用串行派发和写入凭据 |
| `parallel_safe` | 声明独立、只读、非终止性操作。不得与写入同时启用 |
| `confirm` | 同步返回 `Wait("confirm", prompt, reference)`。配置后自动启用写入语义 |
| `thread_limit` | 同步函数的线程并发上限，须为正整数。异步函数不可设置。缺省在事件循环中直接调用同步函数 |

签名或标注不受支持时抛出 `TypeError`。线程与模式配置不合法时可能抛出 `ValueError`。复杂模式可手工提供 `ToolSpec` 和 `Tool`。类型范围见[模型协议](model.md#structured)。

跨进程恢复请在首次注册时设置稳定的 `version`，例如 `@tool(version="1")`。省略时只适用于本次注册，保存时会提示。改变业务语义应升级版本，旧记录按[迁移说明](../releases/migration-rc10.md#已存数据)处理。

## Tool

[源码](../../src/yawn_agent/tools.py#L70)

```text
Tool(
    spec: ToolSpec,
    execute: Callable[[dict[str, object]], Awaitable[str | ToolOutput]],
    *,
    parallel_safe: bool = False,
    group: str = '',
    version: str = '',
    discoverable: bool = True,
    writes: bool = False,
    confirm: Callable[[Invocation], Wait] | None = None,
    context: str = '',
)
```

`spec` 是模型可见规格，`execute` 接收参数字典并异步返回字符串或 `ToolOutput`。`context` 指定运行期注入参数名，该名称不得出现在开放给模型的参数模式中。手工定义需要显式限制额外属性。公开构造签名省略内部线程槽参数。

绑定信息包括工具名称、版本、上下文参数名、写入标志、分组、确认要求和参数模式。实现、权限或资源语义变更时由宿主更新版本。直接调用 `execute` 不经过运行循环的权限、计量及审批步骤。

### Tool.normalize

```text
Tool.normalize(values: object) -> dict[str, object] | Literal[False]
```

校验原始参数并填入缺省值，返回新字典。约束失败返回 `False`。无参数工具可能成功返回 `{}`，调用方应使用 `is False` 判断失败。

### Tool.accepts

```text
Tool.accepts(values: object) -> bool
```

仅返回参数是否通过静态模式检查，不检查实时许可。

### Tool.restrict

```text
Tool.restrict(**choices: list[object]) -> Tool
```

以字段名和允许值列表收窄标量枚举，返回新绑定。同步影响可见模式与派发校验。超出原约束或排除原默认值会抛出 `ValueError`，不存在的字段会引发 `KeyError`。

`binding` 是由版本、模式和执行属性生成的工具绑定摘要，用于恢复时核对。跨进程应显式指定稳定版本。

## Invocation

[源码](../../src/yawn_agent/tools.py#L429)

```text
Invocation(
    call: ToolCall,
    arguments: dict[str, object],
    step: AgentRound,
    index: int,
    number: int,
    preamble: str = '',
    raw_arguments: dict[str, object] = {},
    operation_id: str = '',
)
```

预检及执行回调的输入。`call` 保存原始提案，`raw_arguments` 为解析后的原始字典，`arguments` 为规范化后的参数，`preamble` 为助手前置文本。调用方应将参数视为只读。`step` 保存推理条件，`index` 从 0 标识当前批次位置，`number` 从 1 标识累计调用位置。`operation_id` 在派发需要记录的写操作时分配。

## CallCheck

[源码](../../src/yawn_agent/tools.py#L443)

```text
CallCheck(
    call: ToolCall,
    arguments: dict[str, object] | None = None,
    visible: bool | None = None,
    schema: str = 'unchecked',
    permission: str = 'unchecked',
    reason: str = 'unchecked',
    rejection: ToolOutput | None = None,
)
```

预览结果中的单项静态检查。`call`、`arguments` 分别表示提案与可用参数。`visible`、`schema`、`permission` 分别记录可见性、模式检查与许可判断。`reason` 为结论，`rejection` 可携带预检拒绝输出。只读属性 `ready` 仅检查 `reason == "ready"`。正式派发仍须通过动态授权。

## ToolContext

[源码](../../src/yawn_agent/tools.py#L41)

```text
ToolContext(
    task_id: str,
    run_id: str,
    operation_id: str,
    current: Callable[[], Awaitable[bool]] | None = None,
    *,
    step: int = 0,
    deadline: float | None = None,
)
```

函数声明至多一个无默认值的 `ToolContext` 参数，框架在派发时注入。`task_id` 与 `run_id` 关联任务和执行。`operation_id` 是写入对账标识，普通读取通常为空。`current` 是可选异步复核函数，工具内部另有排队或重试时应在实际请求前复核。离开执行函数后绑定失效。`step` 是从零开始的提案轮次。`deadline` 使用 `time.perf_counter()` 所在的进程内时钟，空值表示没有任务截止点。

### ToolContext.progress

```text
async ToolContext.progress(done: int, total: int, stage: str) -> None
```

异步上报计数和阶段码。要求整数满足 `0 ≤ done ≤ total`，阶段匹配 `[a-z][a-z0-9_]{0,23}`，否则抛出 `ValueError`。每次工具执行最多上报 32 次。阶段码不得夹带参数和业务正文。

## ToolOutput

[源码](../../src/yawn_agent/tools.py#L459)

```text
ToolOutput(
    content: str,
    stop: bool = False,
    cacheable: bool = True,
    status: Literal['success', 'failed', 'invalid', 'denied', 'cancelled', 'interrupted', 'unknown'] = 'success',
    retryable: bool = False,
)
```

`content` 必须为文本，否则抛出 `TypeError`。函数绑定器直接接受字符串或本对象，其余可编码返回值转为 JSON。正常返回后发生序列化错误时，写入凭据仍可能记录成功。

| 字段 | 运行语义 |
| --- | --- |
| `status` | `success`、`failed`、`invalid`、`denied`、`cancelled`、`interrupted` 或 `unknown`。写工具只在确认失败时报告 `failed` |
| `stop` | 要求终止后续工具派发。普通停止对应 `stopped`，未确认等状态保留专用原因 |
| `cacheable` | 成功结果是否可参与读复用。其他状态强制关闭 |
| `retryable` | 允许上层判断是否可重试，影响重复失败统计，不会直接发起重试 |

`unknown`、`cancelled` 和 `interrupted` 强制停止且禁止自动重试。写入执行中的取消或中断按未知结果处理。

## 批次处理

1. [预检](../../src/yawn_agent/batch.py)检查调用 ID、额度、目录、JSON 和参数模式。标准模式中，非法参数会拒绝整批。预览只生成计划和检查记录。
2. [执行](../../src/yawn_agent/batch.py#L373)按序检查授权、审批和停止条件。等待授权之后重新检查停止信号与当前工具目录。相邻安全读只在标准运行且没有动态许可、当前身份守卫、提前停止回调、读缓存、会话审查、已有审批答复或输出投影时尝试并发。切组时原读取引用立即失效，在途操作不得重新填入新目录。接收外部写入结果也会清除此前的读取。宽度受本地和共享限制。并发结果按提案顺序归并。
3. [派发](../../src/yawn_agent/batch.py#L521)在线程排队、流阻塞或观察者运行后复核绑定，认领共享额度，必要时保存写前意图，再进入工具函数。
4. [回填](../../src/yawn_agent/agent.py#L692)仅提交已完成前缀。裁短提案时移除原供应商续接状态。审批或未知写入通过检查点保留后缀，避免重复回填。

完整的批次只有一个输出顺序。若写入已派发而结果转换失败，已生成文本条数可能少于执行位置。串行按记账位置保存后缀，并行中断按实际开始的提案 ID 保留尚未派发的项。没有形成连续前缀的已开始读不保证带回正文。通过写入凭据补齐已生效操作的中性结果。详见[故障恢复](recovery.md)。

串行与并行按提案顺序统计连续的同键非重试失败或复用。第二次标准工具结果附带纠偏提示，达到三次后停止新派发并尝试收尾。已启动的并行组允许完成。新成功、可重试结果或新纠偏会重置连续统计。该统计限本次推理循环，跨恢复防失控仍依赖累计预算。不同无效 JSON 可以在整批解析时直接终止。

写入指纹包括工具名、规范化参数、审批种类及引用。保留同一提案批内不同位置的意图。后续轮次以较早轮次最近的同键凭据为准。成功时复用，已证实未执行时允许新的合法提案，未知时必须先对账。开启或关闭 `persist` 都记录明确失败的写入。`dispatched=True` 表示进入工具执行器，参数对象构造失败时可能尚未进入业务函数。跨任务去重仍需可信业务键。

## ReadCache

[源码](../../src/yawn_agent/tools.py#L488)

```text
ReadCache(key: Callable[[str, dict[str, object]], str | None], duplicate: Callable[[int], str])
```

运行内的重复读取策略。`key(name, arguments)` 返回稳定键或 `None`。缺少键或派发显式写工具时清除旧读。命中时调用 `duplicate(原推理轮次)` 生成提示，轮次从 1 开始。只有成功且可缓存的读取能成为新来源。

运行只保存原调用 ID 和轮次，不重复保存原文。上下文裁剪后须使相应读记录失效。标准运行自动处理，原生宿主应使用 [compact_tools](context.md#compact_tools) 通知本轮 `forget_reads`。

## call_key

[源码](../../src/yawn_agent/tools.py#L478)

```text
call_key(name: str, arguments: dict[str, object]) -> str
```

按工具名与排序后的 JSON 参数生成稳定字符串。参数须可序列化且数值有限。该键包含原始业务值，不能直接用于公开日志。跨资源复用时将数据版本和归属纳入宿主的键设计。

## WriteLedger

[源码](../../src/yawn_agent/tools.py#L500)

```text
WriteLedger()
```

宿主可选的进程内写入登记表。按规范化键记录运行中和已结算结果。实例由调用方管理，未提供自动淘汰、跨进程互斥或持久化。标准运行的 `WriteReceipt` 独立处理写后恢复。

### WriteLedger.claim

```text
WriteLedger.claim(key: str) -> dict[str, Any] | None
```

同步认领。新键返回 `None` 并占用，已结算的键返回结果深拷贝，正在执行的键抛出 `WriteInProgress`。应在第一个异步副作用之前完成认领。

### WriteLedger.record

```text
WriteLedger.record(key: str, outcome: dict[str, Any]) -> None
```

为已认领的键保存结果深拷贝。键未认领时抛出 `ValueError`。登记结果不释放执行占用。

### WriteLedger.release

```text
WriteLedger.release(key: str) -> None
```

释放认领状态，保留已登记结果。仅认领成功的调用方负责在退出时释放。结果未知时先由业务层保留核实责任。

## WriteInProgress

[源码](../../src/yawn_agent/tools.py#L495)

`RuntimeError` 子类，表示同一登记表内相同键的操作尚未释放。

## 验证依据

[预览与授权](../../tests/test_guards.py) · [批次与并行](../../tests/test_tools.py) · [工具选择](../../tests/test_selection.py) · [写入登记](../../tests/test_plans.py#L30)

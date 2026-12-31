# 上下文、历史留存与大结果存储

[项目文档](../README.md) / [API 参考](README.md) / YawnAgent 0.7.0rc6

标准会话使用 `Message` 序列，原生宿主可以保留字典形式的消息。两种格式的窗口算法和适用范围不同。

| 数据范围 | 管理入口 | 生命周期 |
| --- | --- | --- |
| 已提交历史 | `AgentSession.messages`、`history_chars` | 跨任务保留，成功提交时执行留存策略 |
| 当前请求 | `Agent.window`、`Agent.context`、`turn(context=...)` | 每次请求重新组装，可裁剪、摘要或附加临时资料 |
| 尚未完成的任务 | `Checkpoint.history`、`protected_from` | 保存配对记录，恢复时保护仍需处理的部分 |
| 外置结果 | `Results` | 独立的文件所有权、版本、过期时间和清理策略 |

## ContextWindow

[源码](../../src/yawn_agent/context.py#L475)

```text
ContextWindow(
    chars: int,
    tool_chars: int = 4000,
    summarize: Callable[[tuple[Message, ...]], str] | None = None,
)
```

`chars` 限制模型可见的计量字符总数，`tool_chars` 限制已完成工具结果的正文长度。两者必须是正整数，否则抛出 `ValueError`。计量包括正文、调用关联 ID、工具名、参数串、媒体来源与格式长度。计量不包含媒体二进制内容、供应商封装和真实 token 开销。

`summarize` 接收被淘汰的消息元组，同步返回摘要。仅在有淘汰且仍有摘要空间时调用。输入已剥离媒体和续接对象，仍可能含有敏感文字或工具参数。非空摘要以带 `[history]` 标记的助手消息注入当前视图，不自动替换会话存档。

### ContextWindow.fit

```text
ContextWindow.fit(messages: tuple[Message, ...], *, protected_from: int) -> tuple[Message, ...]
```

`protected_from` 是受保护输入的起始索引，必须在 `0` 到消息数之间，含两端。超出范围抛出 `ValueError`。返回满足窗口规则的消息元组，原元组不被修改。

1. 跳过固定系统及开发者消息，识别完整对话轮次和连续的助手提案、工具结果。未完成批次会向前移动保护边界。
2. 对已配对工具正文应用单项长度上限。必要时淘汰较早的完整轮次和早期完整工具批次。
3. 若仍超限，进一步缩短最近的可裁剪工具结果。无法容纳必要输入时抛出 `ContextOverflow`。
4. 消息被删除或缩短后，移除依赖已变化前缀的后续私有续接状态。若配置摘要且有空间，插入摘要。

## ContextOverflow

[源码](../../src/yawn_agent/context.py#L212)

`ValueError` 子类。表示必要消息无法容纳，或发现孤立工具结果、错误调用关联、重复 ID 等无效批次。标准执行循环在上下文准备路径将其转换为 `context_limit`。

## 历史索引与成本

[会话索引](../../src/yawn_agent/context.py#L307)为普通历史行维护累计字符偏移，为固定消息维护位置。成功提交通常只验证并追加增量。留存按完整轮次处理，每条非固定消息至少计一个字符。单轮超过整个留存上限时该轮可能全部淘汰，固定指令与未完成交换另行保护。

[窗口选择](../../src/yawn_agent/context.py#L484)在索引有效、未启用摘要、请求尾部以用户消息开始时，优先二分定位后缀并校准轮次边界。空行和超长工具结果可能使留存计量与可见计量不同，差异接近当前窗口时改为从尾部局部计量。正式历史仍保留原有工具正文。

列表编辑会使索引失效，下一次提交可能需要重建。完整恢复、固定消息、头部淘汰、摘要、未开启窗口的全历史请求和全量快照仍可能随历史增长。性能数据见[混合历史测量](../performance/performance-rc5.md)。

## Results

[源码](../../src/yawn_agent/results.py#L35)

```text
Results(
    directory: Path,
    *,
    owner: str,
    version: str,
    expires: float,
    allowed: Callable[[], bool],
    threshold: int = 2048,
)
```

管理受控目录中的 UTF-8 文本及索引。`directory` 应为独立的私有目录。`owner` 和 `version` 必须非空，`expires` 为绝对 Unix 时间戳，`allowed` 同步核实当前权限，`threshold` 为正的投影字符阈值。非法参数抛出 `ValueError`，无权访问、归属不符或已过期抛出 `PermissionError`。

`scope: str` 为当前存储代次标识，`reads: int` 记录实际打开文件映射查询的次数。会话应同时绑定 `scope=store.scope`、`current=store.current`，并在定义上设置 `project=store.project`。引用本身没有授权效力。保存和查询均为同步操作，宿主负责控制阻塞时间、写入互斥与过期清理。

### Results.current

```text
async Results.current() -> bool
```

异步返回权限、有效期、清单和文件状态是否仍有效。对同一会话的历史摘录和复用结果也应执行该检查。

### Results.save

```text
Results.save(text: str) -> str
```

保存原文，返回不透明引用。每 256 行建立 UTF-8 字节偏移，写完文件后替换清单。未授权时拒绝保存，文件系统错误向上传播。

### Results.project

```text
async Results.project(item: Invocation, result: ToolOutput) -> str
```

必须等待返回值。正文长度不超过阈值时在当前线程直接返回正文。超限时通过 `run_blocking` 写数据文件和行索引，调用线程复核授权并替换清单。取消时先等待写线程结束，再清理未发布文件。清单与文件身份检查仍是同步操作。成功外置后返回含 `ref`、`chars`、`tool` 的 JSON。非成功结果另带 `status`。投影发生在工具函数返回后，无法消除生成原文的成本。

### Results.query

```text
Results.query(
    ref: str,
    keyword: str = '',
    start: int = 1,
    end: int | None = None,
    limit: int = 10,
) -> dict[str, Any]
```

按引用、关键词和行范围读取。行号从 1 开始，`end` 包含在内。`limit` 为 1 至 50，关键词最长 128 字符且不得含换行。无效范围抛出 `ValueError`，未知引用或无权访问抛出 `PermissionError`。

返回字典包含 `lines` 和 `next`。每条命中含 `number`、`text`，行截短时带 `truncated=True`。读取下一页时将 `next` 传入 `start`，为空时结束。

### Results.clear

```text
Results.clear() -> None
```

删除当前代次登记的结果文件和清单。若清单已替换则拒绝删除新代次。调用方仍需独立清理会话及已导出副本。

## 原生文本窗口

## anchored_window

[源码](../../src/yawn_agent/context.py#L79)

```text
anchored_window(
    history: list[dict[str, Any]],
    *,
    previous: tuple[str, int] | None = None,
    marker: str = '…',
    budget: int,
    max_count: int,
    drop_ratio: float = 0.4,
    message_chars: int = 1500,
) -> Window
```

针对字典式文本历史生成以用户消息开始的稳定窗口，仅保留 `role` 与 `content`。不适用于需要原样保留附件、工具提案或供应商私有对象的历史。`previous` 为同一会话上次返回的锚点。

首次按字符和条数装入后缀，已有锚点且未超限时尽量保留起点。超限后按 `drop_ratio` 一次留出余量，比例限制在 0.2 至 0.8。最后一条消息不经过 `message_chars` 截短，因此 `budget` 不是严格输出上限。找不到可用的用户起点时可能返回空消息列表。

## Window

[源码](../../src/yawn_agent/context.py#L48)

```text
Window(
    messages: list[dict[str, str]],
    start: int,
    moved: bool,
    reason: str,
    chars: int,
    dropped: int = 0,
    anchor: tuple[str, int] | None = None,
)
```

`messages` 为选择结果，`start` 与 `dropped` 表示起始位置和跳过的前缀条数，`chars` 为保留正文字符数，`anchor` 供下一次使用。`moved` 表示是否重新选取窗口，`reason` 可为 `empty`、`fresh`、`kept`、`anchor_gone`、`over_budget`。

## clip_message

[源码](../../src/yawn_agent/context.py#L35)

```text
clip_message(text: str, limit: int, *, marker: str = '…') -> str
```

超限时保留约三分之二头部和三分之一尾部，插入 `marker`，可用 `{n}` 显示省略的字符数。标记长度额外计算。`limit <= 0` 时返回原文。

## compact_tools

[源码](../../src/yawn_agent/context.py#L161)

```text
compact_tools(
    history: list[dict[str, Any]],
    *,
    budget: int,
    keep_recent: int,
    shorten: Callable[[str], str],
    on_compact: Callable[[set[str]], None] | None = None,
) -> int
```

原地替换旧工具行，返回缩短的行数。预算计入正文和工具参数串。末尾 `keep_recent` 条消息保持原样，仅应用比原文短的 `shorten` 结果。开始压缩后以降至约一半预算为目标，无法压缩时不保证达到目标。

首次替换后，后续带私有回放状态的助手字典子类会转成普通字典。`on_compact` 接收受影响的调用 ID 集合。启用读缓存的原生计划应传入当轮 `step.forget_reads`。负数预算或保留数抛出 `ValueError`。

## 验证依据

[上下文窗口](../../tests/test_context_window.py) · [大结果读取与授权](../../tests/test_results.py) · [日志调查](../../examples/investigate.py)

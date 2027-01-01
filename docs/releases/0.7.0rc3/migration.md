# YawnAgent 0.7.0rc3 公开 API 审计与迁移

第一次接入时，如果已有实现 `async complete(request)` 的模型，只需导入 `Agent`。复用定义，每个身份单独建立会话。没有显式的流式、纠偏或委派需求时，直接 `await session.run("问题")`。自写模型端口时再导入 `Reply`。推理适配器持有的客户端由宿主管理，可参考[适配器示例](https://github.com/Wohaokunr/yawn-agent/blob/1b81da3575a962847feb5418b59b227fb4982797/integrations/yawn-agent-inference/examples/calculator.py)。

## 类型推导与迁移

下面三行放在异步函数里，假设已有 `model`、`Agent` 和两个可信数据类 `Answer`、`Note`。原先只为声明形状而写的 `Structured(Answer)` 可以直接改为 `Answer`。

```python
session = Agent(model, output=Answer).session(scope="review")
answer = (await session.run("给出答案")).require()                 # Answer
note = (await session.run("写一句批注", output=Note)).require()    # Note
```

- 单次覆盖只影响本次任务。下一次未指定 `output` 时继续使用默认类型。读取 `result.value` 仍需处理 `None`。需要自定义校验时传 `Structured(Answer, validate=check, rules=hints)`，内部复用同一套结构校验和修正逻辑。
- 异构团队通过 `await team.collect(prompts, output=Answer)` 让本次所有结果都有统一类型。按成员动态改变合法候选时，传 `output=lambda name: contract(name)`，回调返回同一结果类型的 `Structured`。不要假定静态检查器能从异构字典里推导出每个键的不同返回类型。
- `tool(total)` 可注册接收 `list[int]` 的函数，返回 `Tool`。函数参数的注解用来构造运行时契约。Python 3.10 下的推导示例和负例见 [typing_output.py](../../../tests/typing_output.py)。`output=42`、`allowed_tools="private"`、`tool(42)` 以及给字符串键团队传整数键都是错误用法。给工具白名单传 `frozenset({"private"})`。
- 手动构造结果时，只有首个 `text` 可用位置参数。用 `AgentResult(reason="budget")` 表达预算耗尽，`exhausted` 从原因推导。原来内部使用的 `ToolPlan` 不再存在。宿主仍传 `RunPlan`，保留业务自己的多模态消息、审批事务与回填逻辑。
- 不确定写入必须核实目标端的实际操作，再用 `session.reconcile(op.id, outcome="success")` 或 `"not_executed"`。其中 `op` 是 `session.checkpoint.writes[-1]`，模型给的 `call.id` 只负责配对。证据不足用 `"unknown"` 保持阻塞，不可借清空会话放行。
- `Team.tell` 现在返回在途收件人的回执映射。只有宿主确实交付后，才从同步 `on_result` 返回 `True`。队列超时、复核、成员离开、局部存档和旧游戏存档的边界见[团队交付与恢复说明](team.md)。

## 54 个名称在何处使用

基准版本是 YawnAgent `a055f79` 和 YawnBot `d904b9ee`。[顶层导出](../../../src/yawn_agent/__init__.py)按职责分为六组。下表每格为**显式引用该名称的 Python 文件数**。示例含基准脚本，适配只看 `integrations/*/src`，测试只看根目录 `tests`，Bot 只看关联仓库 `YawnBot/src`。命中文件分别为 14、2、21、29 个，覆盖导出名称分别为 33、13、39、30 个。

按 AST 统计直接导入和子模块导入后的读取，识别 `from ... import X as Y`、`import yawn_agent as ya` 及 `from yawn_agent import context` 后的属性访问。类型注解、`TYPE_CHECKING` 和函数内导入均计入，同一文件只计一次。未读取的 import、字符串里的程序、反射、经其他模块转出和对象字段间接访问不计。按文件处理别名，不做跨作用域的数据流追踪。数字描述源码依赖范围，不能当作线上调用频次或覆盖率。

有三个名称的四列均为零。`Pending` 作为返回值被 [organize.py](../../../tests/scenarios/organize.py) 等通过 `result.waiting` 读取。`parse_batch` 与 `InvalidToolCall` 在[批次预检](../../../src/yawn_agent/batch.py)成对使用。保留这对接口，已有原生消息的宿主可以复用框架的整批解码和索引错误处理。常规应用无需导入。

### 1. 会话和常用配置

[定义与会话](../../../src/yawn_agent/session.py)持有长期配置和已提交消息，[运行](../../../src/yawn_agent/agent.py)只消费一次，[结果](../../../src/yawn_agent/engine.py)记录这次任务的结论。

| API | 示例 | 适配 | 测试 | Bot | 职责与使用边界 |
| --- | ---: | ---: | ---: | ---: | --- |
| `Agent` | 13 | 0 | 19 | 0 | 复用模型、指令、工具和默认输出契约，同一份定义可以服务多个独立身份。 |
| `AgentSession` | 2 | 0 | 6 | 0 | 会话持有历史、授权绑定和待恢复任务。通常由 `agent.session()` 创建，显式类型供宿主保存会话时使用。 |
| `AgentRun` | 4 | 0 | 14 | 6 | 流式、干预、委派、预演和宿主计划的单次执行入口。一般由 `session.turn()` 创建。 |
| `AgentResult` | 2 | 0 | 0 | 1 | 区分结束原因、计量、待审批项和已验证业务值。普通文本读 `text`，结构化成功值用 `require()`。 |
| `Budget` | 5 | 0 | 13 | 8 | 声明单次上限或共享上限。`remaining()` 还供持久化 Worker 从累计用量计算余额。 |
| `Structured` | 5 | 0 | 5 | 0 | 为数据类增加业务校验、可公开的纠错提示与修正次数。单纯约束形状直接传数据类。 |
| `tool` | 8 | 0 | 15 | 0 | 将可信 Python 函数及注解绑定成可执行工具。`@tool` 和 `tool(fn)` 使用同一函数。 |
| `Message` | 4 | 1 | 7 | 0 | 承载角色、正文、媒体和工具配对信息。纯文本请求传字符串即可。 |

### 2. 模型端口和已有宿主

[模型协议](../../../src/yawn_agent/model.py)传递通用请求与响应。[RunPlan](../../../src/yawn_agent/batch.py)供已经拥有消息装配、工具目录和回放协议的宿主接入。YawnBot 的群聊、群主动发言、私聊、私聊 Worker、WebUI 预演和 RPG 六处均显式使用 `AgentRun` 与 `RunPlan`，没有直接导入 `Agent`。普通应用无需复制这些回调。

| API | 示例 | 适配 | 测试 | Bot | 职责与使用边界 |
| --- | ---: | ---: | ---: | ---: | --- |
| `Model` | 3 | 0 | 1 | 0 | 模型端口的 Python Protocol。只要实现异步 `complete` 就可替换离线模型和真实适配器，无需继承基类。 |
| `ModelRequest` | 9 | 1 | 3 | 0 | 框架交给模型的一次请求，含可见消息、工具、输出上限与实时校验回调。 |
| `Reply` | 13 | 1 | 20 | 9 | 模型交回的正文、调用提案、终止原因与已知用量。宿主计划也使用同一返回类型。 |
| `Media` | 1 | 1 | 1 | 0 | 区分图片、音频、文件来源及格式，让模型适配器按目标协议处理。 |
| `ToolCall` | 9 | 1 | 18 | 1 | 保留模型原始调用 ID、名称和参数文本，供预检和结果回填逐一配对。 |
| `ToolSpec` | 1 | 1 | 2 | 0 | 工具的公开名称、说明与参数模式。无执行函数，供手写契约和协议映射使用。 |
| `ModelError` | 5 | 1 | 8 | 5 | 向宿主报告模型失败类别和已知计量。`require()` 在无法提供成功值时也抛出此异常。 |
| `AgentRound` | 0 | 0 | 0 | 9 | 模型请求前的轮次视图，向宿主提供剩余额度、收尾标记、授权检查和文本回调。 |
| `RunPlan` | 0 | 0 | 2 | 6 | 宿主自备原生上下文时定义单轮推理、预检、执行与回放。仍由同一个 AgentRun 驱动。 |

### 3. 工具派发与去重

[工具定义与执行协议](../../../src/yawn_agent/tools.py)把未校验提案、实际派发和结果分开。注册工具的可见范围由 `allowed_tools` 与激活的分组限定，具体调用还需 `permit` 和当前访问权通过。工具排队后，写入前应再次确认目标身份和版本。

| API | 示例 | 适配 | 测试 | Bot | 职责与使用边界 |
| --- | ---: | ---: | ---: | ---: | --- |
| `Tool` | 2 | 1 | 3 | 0 | 绑定公开模式与执行实现，支持参数收窄、版本及并行安全标记。手写模式或 MCP 映射需要显式构造。 |
| `ToolContext` | 2 | 1 | 2 | 0 | 派发时注入任务及运行 ID，写操作另有操作 ID。支持进度报告和执行前验权，模型不能填入这些字段。 |
| `ToolOutput` | 1 | 1 | 5 | 6 | 明确区分成功、拒绝、失败、未知与提前停止，并约束缓存及重试资格。 |
| `ToolLimits` | 0 | 0 | 3 | 1 | 控制单批调用数、参数长度和并行读取宽度。累计调用数由 Budget 负责。 |
| `Invocation` | 1 | 1 | 0 | 6 | 关联提案、参数、批次位置与轮次，供预检、审批、执行及投影使用。 |
| `CallCheck` | 0 | 0 | 0 | 1 | 预演返回的静态检查明细。`ready` 不能替代实时授权，WebUI 使用它展示诊断。 |
| `ReadCache` | 0 | 0 | 3 | 2 | 由宿主定义可复用读取的键和重复提示。原结果离开上下文后须使相关键失效。 |
| `WriteLedger` | 0 | 0 | 1 | 1 | 在宿主指定的短生命周期内占用写入键、记录结果及释放占用。YawnBot 按回合持有，不提供跨进程持久去重。 |
| `WriteInProgress` | 0 | 0 | 1 | 1 | 区分仍在进行的重复写入与已有结算结果，供宿主拒绝并发重复操作。 |
| `call_key` | 0 | 0 | 3 | 3 | 用工具名和排序后的 JSON 参数形成可比较的键。仅在相同授权和资源版本范围内复用。 |

### 4. 事件、恢复与协作

[事件](../../../src/yawn_agent/events.py)、[检查点](../../../src/yawn_agent/checkpoint.py)、[共享账户](../../../src/yawn_agent/budget.py)和[成员调度](../../../src/yawn_agent/team.py)处理不同期限的数据。长期成员使用 `Team`，临时委派用 `run.child(...)`。宿主已经维护可领取的作业图时才使用 `run_team`。

| API | 示例 | 适配 | 测试 | Bot | 职责与使用边界 |
| --- | ---: | ---: | ---: | ---: | --- |
| `Event` | 1 | 0 | 0 | 1 | 传递阶段、计量、进度与流式文本。流中的临时文本不能直接当作已提交答案。 |
| `Receipt` | 1 | 0 | 0 | 0 | 记录运行中追加输入是否进入上下文、被消费和确认交付。生命周期限于当前进程。 |
| `Wait` | 5 | 1 | 12 | 0 | 由宿主声明确认、提问或外部结果请求，引用必须绑定真实授权与资源版本。 |
| `Pending` | 0 | 0 | 0 | 0 | 带独立应答 ID 的具体待办。按 `pending.id` 传入恢复答案，避免混用工具调用 ID。 |
| `Checkpoint` | 3 | 0 | 4 | 0 | 保存可续做的操作后缀、配对历史和消耗。跨进程加载依靠宿主独占领取，不序列化客户端。 |
| `WriteReceipt` | 1 | 0 | 0 | 0 | 记录实际操作 ID 与写入状态。未知结果要依据目标端证据核销。 |
| `SharedBudget` | 5 | 0 | 6 | 0 | 在单事件循环内共同计量一项任务。共享同一额度的成员须绑定同一个实例，恢复一次后重新绑定。 |
| `Team` | 4 | 0 | 3 | 0 | 长期独立会话的显式通信与并行决策入口。宿主自己选择可见成员、正式提交和公开内容。 |
| `WorkerPool` | 4 | 0 | 2 | 1 | 共享全局和每键的并发上限。只在实际工作时持有名额，避免父任务等待子任务时耗尽资源。 |
| `ready_tasks` | 1 | 0 | 2 | 1 | 验证依赖图并按声明顺序选出可领取任务，不替宿主抢占数据库中的作业。 |
| `run_team` | 1 | 0 | 2 | 1 | 按宿主提供的领取、执行、结算与验权回调推进作业，退出时清理未结束的同伴。 |
| `cancel_and_join` | 0 | 0 | 1 | 3 | 取消并等待异步子任务。已在收尾的任务放入 `pending=`，只等待完成，不再次取消。 |
| `run_blocking` | 1 | 0 | 0 | 0 | 把同步工作移交线程，取消时等线程收尾。阻塞 I/O 仍须自行设置超时。 |

### 5. 历史、窗口与大结果

[ContextWindow](../../../src/yawn_agent/context.py)负责每次请求可见的消息，`history_chars` 限制会话已提交历史，[Results](../../../src/yawn_agent/results.py)负责大正文的私有引用。三者分别约束请求、跨轮保留量和底层数据访问。

| API | 示例 | 适配 | 测试 | Bot | 职责与使用边界 |
| --- | ---: | ---: | ---: | ---: | --- |
| `ContextWindow` | 5 | 0 | 3 | 0 | 在模型请求前按字符预算裁剪并维护工具配对，保留受保护输入。 |
| `ContextOverflow` | 0 | 0 | 1 | 0 | 直接调用 `fit` 时报告必要内容无法装入或工具配对异常。正常运行会把窗口溢出归为 `context_limit`。 |
| `Results` | 3 | 0 | 2 | 0 | 按所有者、资源版本和有效期保存大文本并分页查询。超过阈值的正文投影为可检查权限的引用。 |
| `Window` | 0 | 0 | 0 | 1 | 返回字典消息的已选窗口及下一次定位所需的锚点、原因和统计，供宿主保存定位信息。 |
| `anchored_window` | 0 | 0 | 1 | 1 | 为已有的字典聊天记录选择相对稳定的文本前缀边界，适配 YawnBot 私聊缓存。 |
| `clip_message` | 0 | 0 | 0 | 1 | 按长度保留文本首尾，可自定义截断标记。应给标记另留长度。 |
| `compact_tools` | 0 | 0 | 2 | 1 | 缩短宿主工作列表里的旧工具结果，通过可选回调使读取缓存失效，并清除不再匹配的原生回放状态。 |

### 6. 参数与错误诊断

[解析入口](../../../src/yawn_agent/tools.py)共享严格 JSON 解析，[模式校验](../../../src/yawn_agent/schema.py)负责参数约束。普通注册工具已经自动经过这条路径，不需要手动再解析一次。

| API | 示例 | 适配 | 测试 | Bot | 职责与使用边界 |
| --- | ---: | ---: | ---: | ---: | --- |
| `parse_arguments` | 1 | 1 | 0 | 1 | 要求 JSON 对象并拒绝重复字段及非有限数值。保留异常，适合需要区分解析失败的调用方。 |
| `decode_arguments` | 0 | 0 | 1 | 2 | 在同一解析器外把错误归为 `None`，适合只关心能否解码的预览与提示词记录。 |
| `parse_batch` | 0 | 0 | 0 | 0 | 完整解码一批参数，失败报告首个错误位置。调用 ID、可见性与预算另由运行时预检。 |
| `InvalidToolCall` | 0 | 0 | 0 | 0 | 携带批次错误索引，允许生成针对性修正提示而不回显原始参数。 |
| `unique_json_fields` | 0 | 0 | 0 | 8 | 作为 JSON 的 `object_pairs_hook` 拒绝重复键。宿主解析非工具 JSON 时也能复用。 |
| `normalize_arguments` | 0 | 0 | 1 | 1 | 用宿主给出的标量转换规则处理宿主工具的嵌套参数。严格函数工具维持其自身契约。 |
| `ArgumentError` | 0 | 0 | 3 | 1 | 携带字段路径、规则及可选安全提示，供宿主本地化诊断或生成业务纠错反馈。 |

<details>
<summary>在两个仓库的同级目录布局下复核文件数</summary>

在 yawn-agent 根目录，用 Python 3.10 执行下列脚本。输出先列命中文件数和符号数，再按顶层导出顺序列出四列计数。

```python
import ast
from pathlib import Path

api = Path("src/yawn_agent")
tree = ast.parse((api / "__init__.py").read_text(encoding="utf-8"))
names = ast.literal_eval(next(n.value for n in tree.body if isinstance(n, ast.Assign)
                              and n.targets[0].id == "__all__"))
totals = {k: [] for k in names}
for files in (Path("examples").rglob("*.py"), Path("integrations").glob("*/src/**/*.py"),
              Path("tests").rglob("*.py"), Path("../YawnBot/src").rglob("*.py")):
    counts = dict.fromkeys(names, 0)
    matches = 0
    for path in files:
        source = path.read_text(encoding="utf-8-sig")
        if "yawn_agent" not in source:
            continue
        nodes = list(ast.walk(ast.parse(source)))
        direct, modules = {}, set()
        for n in nodes:
            if isinstance(n, ast.Import):
                modules.update(a.asname or "yawn_agent" for a in n.names
                               if a.name.split(".")[0] == "yawn_agent")
            if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] == "yawn_agent":
                for a in n.names:
                    if a.name in counts:
                        direct[a.asname or a.name] = a.name
                    elif n.module == "yawn_agent" and (api / (a.name + ".py")).is_file():
                        modules.add(a.asname or a.name)
        used = {direct[n.id] for n in nodes if isinstance(n, ast.Name)
                and isinstance(n.ctx, ast.Load) and n.id in direct}
        used.update(n.attr for n in nodes if isinstance(n, ast.Attribute)
                    and isinstance(n.ctx, ast.Load) and isinstance(n.value, ast.Name)
                    and n.value.id in modules and n.attr in counts)
        matches += bool(used)
        for name in used:
            counts[name] += 1
    print(matches, sum(bool(n) for n in counts.values()))
    for k in names:
        totals[k].append(counts[k])
for name, counts in totals.items():
    print(name, *counts)
```

</details>

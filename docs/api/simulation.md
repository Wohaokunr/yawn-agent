# 离散模拟

[接口索引](README.md) · [安装和实验](../guide/town.md) · [源码](../../src/yawn_agent/simulation.py)

## Simulation

```text
Simulation(*, world: World, agents: Sequence[Agent], model: Model | Route | None = None, seed: int = 0, talk: bool = True, concurrency: int = 8, budget: Budget | None = None)
```

按离散时步运行的一组独立居民。无需负责人。`step` 是已经结算的步数，`state` 返回当前世界的深拷贝，仅供研究者读取。下文 `Row` 为 `dict[str, Any]`，使用可在 JSON 中往返的值和字符串键。

- `agents` 必须非空，名字唯一且两端无空格。每个居民的 `model` 优先于公共模型。可以通过 `instructions` 赋予不同的初始信息。模拟提供统一结构化输出约定，覆盖居民原有的 `output`。只重放时可省略模型。
- `concurrency` 为活跃决策数上限。每个居民仍受其 Agent 预算限制。`budget` 是一整个世界共同消费的账户上限，默认 10000 推理轮、10000 个工具名额。设置共享 tokens 上限时沿用共享账户的串行计量。额度耗尽仍可推进环境，无法取得决策的时步记录原因。
- 模型可多轮调用居民已有的只读工具并修订答案。框架拒绝标记为写入的工具和 `ask_team`。普通 Python 回调仍是宿主信任边界。调用方须保证工具、上下文和模型只访问授权的局部数据。不能把真实副作用藏在读工具中。
- `talk` 控制语言通道。关闭后输出模式不含语言字段，物资转移和局部观察仍由世界决定。`seed` 参与每一步的准入顺序和冲突排序，两个序列分别派生。环境随机数由世界独立管理。

### 自定义 World

按 `yawn_agent.simulation.World` 约定实现三个同步方法即可，无需继承。框架只将最终通过校验的动作送入环境。世界需要自行检查当步的资源竞争和物理约束。

| 方法 | 约定 |
| --- | --- |
| `initial(names)` | 输入名字元组。返回初始状态，所有变化的数据都放在状态里。固定规则可放在世界实例上 |
| `observe(state, name)` | 纯读取。返回局部可见信息。必填 `actions` 为动作名到可选目标字符串列表的映射，无目标时用 `[""]`。`nearby` 给出当前能收到交谈的居民名，缺省为空 |
| `advance(state, step, actions)` | 输入可修改的状态副本、从 1 开始的步数和按本步随机优先级排列的 `{名字: (动作, 目标)}`。即使动作表为空也会调用。处理完环境变化后返回按名字索引的反馈 |

每个已提交物理动作必须返回 `{"ok": bool, "reason": str}`。可加 `done: true` 提前完成持续动作、`wake: true` 请求下步复查，以及仅该居民有权看到的结果。对未行动者也可提供 `wake` 或局部事件。`wait` 是框架保留动作，不传入物理动作表。名字、口头表达和私人计划不会被解释成指令执行。

### 决策对象

`action` 必填，`target` 默认空串，`steps` 默认为 1，可重复 1 至 24 步。每个字符串最多 256 个字符。模型可返回 `goal`、`plan` 与 `remember`，分别更新目标、当前计划和个人笔记。重新决策会替换旧计划。持续动作逐步核对目标是否仍然有效，失败后下一步重决策。

启用交谈时 `say` 为文字，`to` 指定附近的收件人，省略则发给当步所有附近居民。`kind` 可自报 `say`、`propose`、`accept` 或 `decline`。交谈随有效意图一起发出，不占额外时步。物理竞争失败也不会撤回已经说出的话。发言时的位置决定收件人，下一步才进入其观察，不会递归执行对方。口头同意不修改世界。

## Simulation.observe

```text
Simulation.observe(name: str) -> Row
```

返回该居民在当前边界若被唤醒将收到的输入副本。`seen` 是世界提供的当前视野。`verified` 保留最近三步的结算反馈，`heard` 为带发送步、说话人和自报类别的转述，保留最新一批及此前最多三条。`notes` 保存最近四条个人笔记。`action`、`target` 和 `remaining` 记录原计划及剩余次数。没有全员名单或全局日志。

## Simulation.run

```text
async Simulation.run(steps: int) -> None
```

推进给定步数并返回 `None`。同一 `run` 内跨居民、跨步复用同配置 Route 的客户端。每步先在同一边界生成局部观察，再按种子排列准入顺序。`map_bounded` 限制独立 `AgentRun` 的并发，`SharedBudget` 记录实际消耗。成功收齐决策后同步结算，全部完成才发布本步。居民使用新执行，跨步记忆只保留在模拟中。持续动作默认跳过推理，新消息、`wake` 或动作失败会触发复查。

多次 `await sim.run(1)` 可以逐步检查 `sim.step`，不会隐式复制全历史。若无需干预，`await sim.run(n)` 还有跨步连接复用的好处。需要导出时再调用 `sim.snapshot()`。

重复并发运行同一实例会报错。外部取消会回收在途任务，不提交未完成的世界步。已发生的推理消耗继续记入共享账户。模型拒绝、结构化输出无效、超时、工具或预算失败均保留原原因。它们不产生主动等待事件。

## Simulation.pause

```text
Simulation.pause() -> None
```

在当前步结算后返回。空闲时调用无影响。再次调用 `run` 即可继续。

## Simulation.stop

```text
Simulation.stop() -> None
```

在当前步结束后关闭该实例，不再允许 `run`。仍可读取快照。

## Simulation.snapshot

```text
Simulation.snapshot() -> Row
```

仅可在结算边界调用。返回初态、居民顺序、随机种子、交谈开关、共享预算和每步记录的深拷贝。`frames` 中的 `observations`、`decisions`、`priority`、`mail`、`outcomes`、`state` 分别记录唤醒输入、意图与实际计量、裁决顺序、当步发出的消息、反馈及结算后状态。快照含私有信息，只交给有权读取的研究者。记录大小随步数和世界规模增长。

## Simulation.replay

```text
Simulation.replay(record: Row) -> None
```

在全新实例上使用受信任日志，按记录的意图重跑世界，逐步验证输入、行动、投递、裁决和状态。模型与工具都不会被调用。校验成功才接管终态、私人记忆、未完成行动和预算。原有消耗不会清零，当前限额可以进一步收紧。恢复需要相同规则、初态、居民顺序、种子和交谈条件。模型及回调由调用者重新提供。恢复耗时随录制长度增长，重放不负责回滚外部操作。

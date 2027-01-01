# YawnAgent 0.7.0rc2 本地交付报告

2026-12-29 · Windows x64 · Python 3.10.19 · 纯标准库核心

**结论**　长期成员绑定一次会话，每轮传决策规则，宿主独占业务状态。七人狼人杀在相同的 38 次决策下，公开记录逐行相同，模型输入字符减少 34.2%。投票中途强制退出后，已提交的五票没有重投，未完成请求的消耗也保留了。YawnBot 已安装这套候选包，私聊 Worker 已迁移到框架回执和统一取消清理。

[完整狼人杀源码](../../../examples/werewolf.py) · [五个框架的版本、主线和测试依据](../../research/frameworks.md) · [可复现性能对照](../../performance/performance.md) · [七对原始样本](../../performance/data/performance-samples.json) · [升级注意事项](../../../CHANGELOG.md)

## 1　从一次决策开始

在已安装核心 wheel 的 Python 3.10 环境中运行下面这段代码，输出 `2`。无需密钥或推理适配器。

```python
import asyncio
from dataclasses import dataclass
from yawn_agent import Agent, Reply, Structured

@dataclass
class Vote:
    target: int

class Local:
    async def complete(self, request):
        return Reply('{"target":2}')

session = Agent(Local()).session()
result = asyncio.run(session.run("投票", output=Structured(Vote)))
print(result.require().target)
```

[类型断言](../../../tests/typing_output.py)覆盖默认输出、单轮覆盖、底层运行和并行收集。`value` 为 `Vote | None`，`require()` 为 `Vote`，缺少有效结果时抛出 `ModelError`。需要区分超时、拒绝和校验失败时先检查 `reason`。

下段可接在上面。即使下一轮更换候选或输出类型，也沿用同一份已提交历史。

```python
from yawn_agent import Budget, Message

vote = Structured(
    Vote,
    validate=lambda v: v.target in {1, 2} or "eligible",
    rules={"eligible": ("$.target", "请从当前候选中选择。")},
)
reply = asyncio.run(session.run(
    "重新投票", output=vote, context=(Message("user", "候选 1、2"),),
    budget=Budget(rounds=2), allowed_tools=frozenset(),
))
print(reply.require().target)
```

在长期异步应用内用同一事件循环直接 `await session.run(...)`。完整的两人通信与收集代码见 [README](../../../README.md)。

## 2　执行路径与公开接口

| 需求 | 0.7.0rc1 和原示例 | 0.7.0rc2 的执行路径 |
|---|---|---|
| 每轮动态决策 | 示例反复构造 Agent、AgentRun，手工拼视角 | [session.run / turn](../../../src/yawn_agent/session.py#L191) 绑定类型、临时消息和上限，沿用同一 AgentRun |
| 纠错 | 业务校验只给根路径，反馈混入待提交历史 | [Structured.parse](../../../src/yawn_agent/tools.py#L352) 解析规则，[请求构造](../../../src/yawn_agent/agent.py#L1012)追加最后一条反馈，通过后才提交正式结果 |
| 私信与发言 | 裁判维护公报游标，顺序收票 | [Team](../../../src/yawn_agent/team.py#L209) 只保存成员映射。tell 显式指定接收者，逐个 run 控制发言顺序，collect 独立决定、按输入次序返回 |
| 多人续做 | Checkpoint 记录单任务，缺少整局账户和会话组合 | [session.snapshot](../../../src/yawn_agent/session.py#L150) 与 [SharedBudget.restore](../../../src/yawn_agent/budget.py#L43) 交给宿主在同一事务中组合 |
| 高级调用 | 需要自管上下文、交付和审批 | 保留 RunPlan、Checkpoint、WorkerPool、run_team 和 [child](../../../src/yawn_agent/agent.py#L163)，继续共用预算、模型和工具执行链 |

**接口审查。** [54 个顶层导出](../../../src/yawn_agent/__init__.py)包括原有 51 个和 Team、cancel_and_join、run_blocking。常用路径只需 Agent、模型协议、会话和返回值。工具注册与参数解析、消息和模型端口、窗口与长结果、事件和审批回执仍有独立使用场景，保留原有入口。没有为投票、对话轮转或阶段单独增加执行器。删去的重复实现集中在宿主工具包装、取消处理和示例历史同步。

- [圆桌](../../../examples/roundtable.py)需要长期成员。[审核](../../../tests/scenarios/team_review.py)需要根据完成结果再派任务，继续用 `run_team`。固定批次的 `Team.collect` 最终复用 [run_concurrent](../../../src/yawn_agent/team.py#L144)，不需要先建动态任务图。`WorkerPool` 负责全局和分组名额。`child` 用空历史、父级权限子集和同一账户执行临时委派，不能替代跨轮身份。
- 调用 `team.tell(text, to=[name])` 定向送达，省略 `to` 才广播。只向空闲成员交付。`collect` 的 `timeout` 含等位时间，单独归类超时、不可用和撤销，`on_result` 可在其他人完成前保存已决项。成员离开后排队项失效，活跃运行收到撤销。父任务取消或非预期错误会等子任务清理。
- `current` 复核实时授权，`permit` 检查单次工具派发。单轮预算和工具集合只能收紧。标准运行不能通过扩展轮数或重新包装已绑定会话绕过限制。`output` 会替换该轮默认合约，权限边界应落在宿主检查中。
- 从五个上游借鉴成员隔离、按次输出推导、输入与历史分离、批内部分提交及显式轮次。舍弃默认负责人模型、外部校验依赖、持久放行、图执行器和独立团队运行时。研究笔记中的 `run_team` 提交点是早期建议，最终固定批次直接在成员完成处提交。上游测试做了源码核对，未运行上游套件。

## 3　故障复现与修复

| 实际故障 | 根因及处理 | 可复核位置 |
|---|---|---|
| 投票纠错成功，历史仍含 `Invalid argument $ (validation)` | 旧路径把内部消息放进待提交列表。现在只注入请求。默认至多修正一次，修正禁用工具且消耗原预算。仅反馈已登记规则、字段路径和审核过的静态提示，普通拒绝仍用安全泛化错误 | [输出测试](../../../tests/test_output.py)、[狼人杀校验](../../../examples/werewolf.py#L70) |
| 等待上下文时阻塞共享账户中的其他成员，过期重试仍可能访问 | token 计量锁仅包围推理与结算，准备后再扣轮次。请求结束后失效，重试复查当前权限。收紧额度后剩余调用次数最低为零 | [账户测试](../../../tests/test_budget.py)、[恢复测试](../../../tests/test_session_snapshot.py) |
| 多轮重复处理全部历史，静态结构重复推导 | 绑定会话提交增量，窗口按消息复用长度，事件只构造一次。最多缓存 64 个静态数据类结构，不缓存成员校验函数和响应。直接核对构造后的类型和值，避免 JSON 往返 | [类型测试](../../../tests/test_typed.py)、[窗口测试](../../../tests/test_context_window.py) |
| 日志生成和建索引阻塞整个事件循环 | [调查示例](../../../tests/scenarios/investigate.py)用 run_blocking 等待线程完成清理，[查询](../../../src/yawn_agent/results.py)跳过不含关键词的块 | [心跳测量](../../performance/performance.md#日志调查与事件循环) |
| Worker 允许计算和提前交付同批通过 | 旧包装仅说明工具已执行，模型尚未读到结果。把成功回执与下一轮交付预检关联，未见证据前不能成功结束 | YawnBot `src/integrations/agent/private/tasks/worker.py:711,783,903` |
| 关闭任务时父级取消被吞掉 | 私聊队列、群聊会话、群聊预处理改用同一个 [cancel_and_join](../../../src/yawn_agent/team.py#L104)，等清理完成并向上传递取消 | YawnBot `4a173227`、[并发测试](../../../tests/test_team.py) |

## 4　完整七人局及恢复

在本机 `yawn-agent` 仓库根目录执行。下面使用独立环境，存档每次新建到不同路径。

```powershell
$py = '..\yawn-wheels\0.7.0rc2\clean\Scripts\python.exe'
& $py -I -X utf8 examples/werewolf.py --seed 7
$db = Join-Path $env:TEMP ("yawn-" + [guid]::NewGuid().ToString('N') + ".db")
& $py -I -X utf8 examples/werewolf.py --seed 7 --save $db --pause-after 1
& $py -I -X utf8 examples/werewolf.py --seed 7 --resume $db
```

- 种子 7 狼人胜，4 好人胜，279 五日平局。离线模型按种子、日、座位和阶段决策，读取自身可见的查验、公开发言、身份声明、指认和往日票型。七席各有不同风格。[裁判](../../../examples/werewolf.py#L134)独占牌面和结算权。两狼定向提议和确认，预言家查阵营，守卫不能连守，同夜行动收齐后统一结算。白天依次发言，暗票收齐才公开，平票不放逐。出局即移出名单。
- 每个决定至多两次请求，单次超时默认 60 秒，可用 `--timeout` 调整，全局 120 轮含纠错。超时或取消暂停推进，启用存档后可重开续做。原例 294 行，现为 545 行，增加主要来自裁判存档、阶段、私信和历史证据。单次调用收敛到 [ask](../../../examples/werewolf.py#L275)，每轮无需创建 AgentRun。
- 真实模式需另装适配器和推理包，配置 `YAWN_DEMO_MODEL`、`YAWN_DEMO_URL`、`YAWN_DEMO_KEY` 后加 `--live`。续做须使用同一种子、模式、模型与地址。提供方会收到各自的私有请求。本轮只走 [InferenceModel → Client → 合成传输](https://github.com/Wohaokunr/yawn-agent/blob/1b81da3575a962847feb5418b59b227fb4982797/integrations/yawn-agent-inference/tests/test_werewolf_adapter.py)，没有调用外部模型。

### 安全续做的提交顺序

1. 用稳定 `scope` 绑定成员，绑定当前的授权函数和工具版本。一次恢复仅重建一个共享账户，全部席位共用它。快照保存账户标识、旧上限和累计消耗，新旧上限取更紧的一侧。
2. [SQLite 裁判](../../../examples/werewolf.py#L84)将版本比较和状态替换放在同一事务。发请求前先持久化扣账，成员完成后提交该成员会话、已决结果及当前公共状态。其他未完成成员沿用上次提交历史。提交之后才公开，接管会推进版本，旧进程不能提交新决定。
3. [强制中断测试](../../../tests/test_werewolf.py#L125)在第一天六张暗票落下五张后用 `os._exit(23)` 退出子进程。恢复读到 16 次已扣推理，公报没有部分票型。只补未决票，整局 20 次，正常 19 次。重开终局没有再次消费。已扣未提交的一次请求不能退回，外部服务可能已收到它。
4. 其他应用还要把等待审批的 `Checkpoint` 一起持久化，加载时独占认领并重新绑定当轮上下文、规则、当前授权。会话快照只含已提交历史及待决标识，不包含执行中的私有对象。调用方不能依赖回调类型或合约摘要判断授权仍有效。未知写入须凭操作编号与目标端证据对账。共享账户有总时限时只在全部空闲时取快照，未结算的 token 用量未知会阻止有 token 上限的继续推理。

**私密边界。** 单席请求、历史、定向消息、事件文本、部分投票、恢复后的席位范围都有离线断言。默认生命周期事件不带原文，类型结构缓存不含本轮数据。工具读取缓存和事件接收端应按授权范围隔离，调用编号也应视为不可信。结构化草稿不开放文本增量。普通输出仍可能复述有权看到的信息，宿主发布前要复核。原始 SQLite 文件含可推导身份的种子、私人账本和历史，明文、仅供可信裁判使用。未验证远端缓存隔离、供应商保留策略或多机并发接管。

## 5　宿主迁移与业务验收

- YawnBot `private/tasks/summaries.py` 删除 `with_receipt`、`record_result`、手动完成集合和交付后重复检查。`WorkerPlan.required_results` 配合框架的 `tool_done/success` 与批次预检，删去重复的 `_worker_tool_content` 处理。用合成任务 `12+17` 复现同批猜测被接受，从 1 轮、2 次工具调用改为 2 轮、2 次工具调用，下一轮先看到 29 再交付。
- YawnBot `private/tasks/queue.py`、`group/conversation.py`、`group/dialogue.py` 移除各自的取消等待逻辑。五份生产文件合计新增 35 行、删除 47 行。保留 `AgentRun(RunPlan)` 和 `Budget.remaining`，原生 Worker 还有邮箱确认、授权、终轮交付和重启后的余额约束。使用统一框架没有改变这些业务规则。
- [离线验收](../../../tests/scenarios/evaluate.py) 8/8 通过。[文件整理](../../../tests/scenarios/organize.py)验证中断后恢复与未知写入停机，[日志调查](../../../tests/scenarios/investigate.py)验证 20 MiB 日志第 1、512、2000、81001 行及拒绝导出，[多成员审核](../../../tests/scenarios/team_review.py)验证纠错、部分完成、修订和阻断。记录中重复写入和越权执行均为 0。宿主验收单独执行，离线报告中的 `host.executed=false` 指脚本本身没有启动 YawnBot。
- 隔离 Python 3.10 只安装核心 wheel，60 项针对性测试通过。已安装的推理适配器 16 项通过。YawnBot 安装后 13 项通过，覆盖运行边界、私聊证据、取消、恢复、目录授权和议程复用。128 个包的依赖检查通过。变更 Python 文件 Ruff 格式与规则检查、核心及重点示例和类型断言的 Pyright 3.10 检查通过。按影响范围测试，未运行全仓套件。

## 6　实际成本及代价

旧版 `0fab166` 和新版 `b333ae8` 使用同一脚本，预热后在同一逻辑核心交替执行 7 对，取中位数。`b333ae8` 之后核心和示例源码无变化。脚本和完整数据见[性能报告](../../performance/performance.md)。

| 工作量 | 旧版 | 新版 |
|---|---:|---:|
| 连续 1600 轮，保留全部历史 | 108.87 ms | 55.79 ms |
| 3201 条消息，重复裁剪 40 次 | 102.07 ms | 46.40 ms |
| 窗口裁剪跟踪峰值 | 420052 B | 323686 B |
| 同类型注册 500 次 / 有效解析 5000 次 | 20.43 / 39.23 ms | 0.49 / 23.48 ms |
| 500 次短会话，3000 个订阅事件 | 26.31 ms | 20.60 ms |
| 20 MiB 调查 / 最大心跳间隔 | 287.09 / 287.08 ms | 121.79 / 17.04 ms |
| 401 条历史检查点保存 / 加载并续做 | 1.930 / 0.630 ms | 0.616 / 0.715 ms |
| 狼人杀固定策略 38 次决策 | 49861 字符，6.21 ms | 32801 字符，4.38 ms |
| 七张票各模拟 20 ms，含轮流发言 | 218.66 ms | 29.07 ms |

**增加的开销也应计入选型。** 单任务恢复含严格解析和续做慢约 13.5%。1600 轮会话跟踪峰值 476259 → 477475 B，释放后两版均为 56 B。完整请求仍遍历历史，长会话要按实际要求设置窗口和留存长度。手工调度 7 人 × 40 轮为 14.62 → 14.53 ms，带成员检查的 Team 为 15.28 ms。七人 560 条消息与预算导出 46561 B，保存 0.744 ms，重建 0.711 ms。启用总 token 限制时计量串行。

种子 7 默认策略 30 → 19 次，输入 38082 → 14366 字符，策略与局长同时变化。性能归因只采用固定策略对照。启用 SQLite 暂停、接管和续做共 124.66 ms，含 47 次提交，每局最慢同步写入中位数 3.73 ms。未测高争用磁盘、进程 RSS、跨日稳定性、在线 token 及费用。

## 7　版本、提交和本机产物

保留 0.7 系列候选版本。常用调用和推理适配器协议兼容，结构化草稿流、绑定会话重配置和带输出合约的旧检查点有行为变化。升级前应在原环境完成或对账旧的待决任务，避免跨版本直接恢复结构化任务。

| 仓库 | 本轮本地提交，按时间排序 |
|---|---|
| yawn-agent · main | `0fab166` 原样保留用户示例、测试、README，`a18a5d7` 类型和纠错，`59099de` 恢复，`ac3e7ac` 多成员和调研，`c211a5a` 热路径，`e5906e8` 狼人杀，`48ee279` 计量与授权，`369763a` 调查，`c5c1d8e` 基准，`b333ae8` 模型目标与私聊，`1fd0e55` 版本和构建说明，`8d68916` 最终数据 |
| YawnBot · 0.1.0 · codex/agent-unified-memory | `ec1a1a3e` Worker 交付，`4a173227` 取消清理，`560f1aa5` 哈希锁定与回滚说明 |
| yawn-inference · 0.1.11 · main | `d2cddad` 未修改。现有协议与重试授权足够，沿用 yawn-agent-inference 0.7.0rc1，适配包只增加仓库测试 |

相对于三个仓库的父目录，`yawn-wheels/0.7.0rc2/final/` 包含三个 wheel、核心源码包、`SHA256SUMS`、`evidence/offline.json` 和 `evidence/yawnbot.xml`。核心 `yawn_agent-0.7.0rc2-py3-none-any.whl` 的 SHA-256 为 `1503a12359417441ac063304eca6e9f996c2e2dd544d553e39efe3e6da9a7a45`。干净解释器位于 `yawn-wheels/0.7.0rc2/clean/Scripts/python.exe`。YawnBot 的 `deploy/ai/requirements.txt` 已锁定实际安装的三个哈希。

旧包留在 `yawn-wheels/0.7.0rc1/final/`。回退需同时恢复对应的宿主代码和安装清单，旧核心没有新增的取消接口。用户原有的 YawnBot 前端、附件和更新文档改动未纳入提交。全程未推送、发布、部署或调用付费模型，使用合成任务和临时目录。

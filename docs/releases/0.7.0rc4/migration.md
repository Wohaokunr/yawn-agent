# 从一次对话到可恢复的应用

初次接入请先看[中文使用指南](../../guide/README.md)，其中有安装步骤、可独立运行的示例和故障排查表。本文侧重 API 速查与 rc3 迁移。

适用于 Python 3.10 及以上，核心 0.7.0rc4 无第三方运行依赖。需要供应商协议时安装适配器 0.7.0rc2 和 yawn-inference 0.1.13。以下两个例子都只用核心包，离线可直接运行。

## 第一轮只需要模型和会话

```python
import asyncio
from yawn_agent import Agent, Reply

class Echo:
    async def complete(self, request):
        return Reply(request.messages[-1].text, tokens=2, attempts=1)

chat = Agent(Echo()).session()
result = asyncio.run(chat.run("你好"))
print(result.text, result.committed, result.tokens)
```

同一身份的下一轮继续用 chat。不同身份使用不同会话。固定指令写在 Agent 的 instructions，跨轮历史在 session.messages。用 `context=(Message("user", text),)` 给当前轮补充获准访问的临时信息。模型能在答复中复述它，宿主仍需审查。`ContextWindow(1400)` 限制给模型的字符，`session(history_chars=2800)` 限制长期留存，两者可以单独使用。

## 一个需要用户确认的工具

```python
import asyncio
from yawn_agent import Agent, Budget, Reply, ToolCall, ToolContext, Wait, tool

class Local:
    async def complete(self, request):
        if request.messages[-1].role == "tool":
            return Reply("已保存", tokens=2)
        call = ToolCall("proposal", "save", '{"name":"demo"}')
        return Reply(tool_calls=(call,), tokens=3)

written = {}

def save(name: str, ctx: ToolContext):
    written.setdefault(ctx.operation_id, name)
    return "ok"

async def main():
    action = tool(save, writes=True, version="v1",
                  confirm=lambda item: Wait("confirm", "保存这条记录？", "record-v1"))
    session = Agent(Local(), [action], Budget(tokens=5)).session(scope="example")
    pending, = (await session.run("保存")).waiting
    result = await session.resume({pending.id: True})
    assert result.committed and result.tokens == 5 and len(written) == 1
    print(result.text)

asyncio.run(main())
```

示例的字典只在当前进程生效。真实写入要把 `ctx.operation_id` 传给目标端，在同一事务内查重并完成变更。工具声明自身可以要求确认。会话的 `review` 可按业务提出 confirm、ask 或 external。审批 ID、模型调用 ID 和目标操作 ID 属于不同阶段。使用 `permit(call)` 复核工具、`current()` 复核身份，检查函数应能重复调用且无副作用。`allowed_tools=frozenset({...})` 进一步收窄可见集，工具组通过 `run.activate(...)` 选择。线程工具须在底层限制 I/O 时间，等待线程退出可能超过运行期限。

## 常用入口和诊断

| 需求 | 直接用法 |
|---|---|
| 每轮更换结构 | 可信 dataclass 传给 `session.run(text, output=Choice)`。`result.require()` 取验证后对象，`value` 可能为空。`Structured(Choice, validate=..., repairs=1, rules=...)` 让校验器返回布尔或预定规则键。纠错关闭工具并继续扣原预算。不要把私密错误信息写进规则提示 |
| 观察与文本流 | 元数据交给 `agent.session(on_event=observe)`。需要增量文本时先取 `run = session.turn()`，进入 `async with run.stream(text) as events` 再异步迭代，退出后检查 `run.result`。结构化任务不推送临时正文。普通增量内容只供授权方预览 |
| 纠偏与暂停 | 对同一个活跃 run 调 `run.steer("更正", kind="correct", scope=...)`。note 追加，correct 还会阻止尚未派发的旧提案。pause 在安全位置暂停，cancel 和 revoke 尝试中断。未消费的回执由宿主重投。收到实际送达凭据才调用 `await run.mark_delivered(result)` |
| 正常恢复 | `await session.resume(answers)` 创建新 run，沿用 task_id 和累计量。曾用动态配置就通过 `session.turn(output=..., context=..., budget=...).resume(answers)` 重新绑定。`inference_only=True` 适用于只差回答且无需外部回填的任务 |
| 协作 | 独立 session 交给 `Team`，用 `tell` 明确收件人、`collect` 收集，`context` 按席提供资料，`on_result` 内同步核验资料版本和身份。参见[接受、回滚与恢复](team.md) |
| 大结果与恢复 | `Results` 外置数据，调用者管理有效期、清理和访问。`snapshot()` 保存已提交会话，待办另用 `checkpoint.dumps(accept)` 和 `Checkpoint.load(source, claim)`。示例见[文件整理](../../../tests/scenarios/organize.py)与[日志调查](../../../tests/scenarios/investigate.py) |

先看 `reason`、`phase`、`committed`、`task_id`、`rounds`、`attempts`、`tokens` 和 `dispatched`。直接调用遇超时、外部取消、模型或宿主异常仍抛出原异常。若需要失败现场，请先持有 `run = session.turn()`，在捕获异常后检查 `run.result`。框架不会替宿主清洗第三方异常正文。不要把异常堆栈、请求、快照或模型参数原样发给用户。

| 可见事实 | 建议动作 |
|---|---|
| 有 `op = session.uncertain` | 先以 `op.id` 查询目标。确认成功或明确未执行后调用 `session.reconcile(op.id, outcome="success")` 或 `outcome="not_executed"`。不能确认就保持阻塞，禁止自动重发 |
| `checkpoint.reconciliation_only` | 权限和私密历史已撤销，不能 resume。解决未知操作、持久保存核实结果后 discard。原宿主仍需作废其他储存副本 |
| waiting / paused | 重新核对权限、目标版本与余额，回答等待项或恢复。已超时的检查点无法通过换新 run 获得时间 |
| budget / usage_missing | 前者已无所需额度或报告超额，后者无法得到完整计量。先核实账本、任务与目标状态。不可从未知推断免费 |
| revoked / rejected / timeout / failed | 先查 committed、业务记录和本地凭据。正文可能已隐藏。只在证实没有未决写入、未接受决定且仍有权限后重新开始 |
| stop / stopped | 普通会话 stop 完成提交。stopped 是工具停止信号。RunPlan 的原生提交与平台送达均由宿主确认 |

## 从 rc3 迁移

- `session.uncertain` 返回 `WriteReceipt | None`。读取操作用 `op.id`，要查看仍获授权的原始模型提案用 `op.call`。对账仅接受操作 ID。
- `Team.collect(on_result=...)` 内返回 None 表示接受，True 表示接受并已交付，False 表示拒绝并回滚本轮记忆。旧回调若把 False 用作“接受但尚未投递”，必须改为 None。回调抛错不撤销其他成员已成功的宿主事务。
- `RunPlan` 删除 after_batch 和 `AgentRun.extend_rounds`。同步 replay 回填并返回 None，异步 replay 在同一函数完成回填、结算并返回 None 或新的绝对轮数上限。共享预算仍有效。`complete(step)` 从 `step.settled_tools` 取之前已成功派发并回填的名称。启用读缓存时将 `step.forget_reads` 传给 compact_tools。回调仅在当次 complete 内有效。保留 `run.settled_tools` 供运行结束后核对。宿主预检仍应保持纯函数。
- 自建推理请求需显式传 `token_budget=step.remaining_tokens` 和 `max_tokens=step.max_output_tokens`，有输入估算时另传 input_reserve。应用自行实现的重试须按所有已收费尝试收紧余额并重新鉴权。依赖适配器翻译 ModelRequest 时自动转发。
- 顶层导出从 54 到 52。批量解析 parse_batch 和 InvalidToolCall 回归工具模块内部使用。宿主可用 parse_arguments、decode_arguments 和 preflight。业务侧无需接触内部 Batch、_Usage 和 _Seat。
- 检查点仍标记格式 1，新字段默认非脱敏。旧加载器不认识新字段。狼人杀存档升至 v3。升级和回退前排空或在原环境核实在途操作，代码、锁文件、解释器环境、未决存档成套切换。禁止新旧实例同时领取同一任务。

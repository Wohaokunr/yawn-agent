# Team 的交付边界、整体存档与七人示例

以下比较固定在本地提交 `d37267b` 与 `7a290fd`。运行时计时见[同环境整体验证](../../performance/performance-rc3.md)。此处的角色、对话、存档均由离线夹具生成。

## 从一条公告到实际交付

`Team` 只持有成员会话、可选的共享工作池和本批占用的席位。它没有消息归档、独立执行器或调度模型。成员之间不会自动转发历史、模型原文或工具。宿主先审查内容，再用 `await team.tell(text, to=[name])` 定向投递，省略 `to` 即广播。临时资料走 `context=`，只影响本次模型请求。

| 时点 | 可观察事实 | 还缺什么 |
| --- | --- | --- |
| 空闲收件人 | `tell` 把同一个不可变 `Message` 追加到各自提交历史，沿用历史上限 | 尚未推理，整轮超限仍可能被淘汰 |
| 在途收件人 | 返回映射里只有这类成员。对应的 `Receipt` 初始为 `pending` | 消息已入队，尚未进入上下文 |
| 组装下一轮 | `in_context` 表示已加入运行上下文 | 模型尚未返回，准备阶段仍可能中断 |
| 有效回复 | `processed` 表示该轮已收到响应并消费输入，未消费的以 `unconsumed` 结束 | 后续校验、授权与业务提交仍可能失败 |
| 决策完成 | 成功会话已写入自己的历史，`collect` 复核成员实例、会话代次和 `current` | 串行宿主事务尚未执行 |
| 宿主回调 | 同步 `on_result(name, result)` 可逐个落盘。失败成员也会通知，先检查 `reason` | 仅本地落盘请返回 `None`，确认真实交付后才显式返回 `True` |
| 汇总 | 再次验权并按输入顺序返回。已离开或撤权成员不交出结果正文 | 已经提交的外部动作无法回滚，宿主仍须在写入点检查业务版本、权限与幂等键 |

`True` 只会为仍在原席位的成功运行标记 `Receipt.delivered`。如果结果只交给宿主保管，例如暗票，回调返回 `None`。对于直接持有的单个运行，使用 `await run.mark_delivered(result)`。两者都要求宿主先取得真实投递凭据。广播先检查全部目标和在途容量，再在同一事件循环内写入。正在等待审批的会话拒收。队满时抛出 `asyncio.QueueFull`。异步权限源之间不具备跨服务事务一致性，私密数据仍需宿主按可信收件名单分发。

## 并发、退出和恢复

- 使用 `team.join(name, session)` 显式加入新会话。迭代 `team` 获得活跃名字。退出通过 `team.leave(name)`，旧任务即使同名、同一会话重入也不会被新席位消费。运行中沿用 `steer(kind="revoke")`。尚未获得外部池槽的等待者在槽位释放或超时后退出，宿主可取消整批并等待清理。已撤权的历史应先清理或换新会话。
- 同一成员同一时间只接受一批 `collect`，重叠提交在启动任何成员前抛出 `RuntimeError`。同一会话的请求请按顺序等待。跨批次有业务顺序要求时，宿主按自己的事务序号提交。不要在已排队的批次外直接抢跑该会话。
- 使用 `WorkerPool(lambda: (4, 1))` 时，批次按启动时的总容量开有限数量的协程。每个成员入场仍由池重新核查总额和每键名额。增加上限不会凭空扩展已开批次。输入、保留的席位、输出仍按成员数占内存。无池时保持全并发。每个 `SharedBudget` 账户 ID 在同一团队必须对应唯一对象，避免把一次恢复拆成多个可花费余额。
- `timeout` 第一段覆盖排队、执行和回调前验权。汇总时整批再共享一个等长的最终验权窗口，防止慢成员耗完推理预算后其他成员全部误判。最坏可接近两倍 `timeout`，另加同步回调和取消清理耗时。外部权限服务挂起时，受影响的结果会被隐藏，超时返回 `timeout`。宿主代码抛错会停批并清理其他成员，已经完成的宿主事务仍然有效。
- `team.snapshot()` 在一个同步调用中取得所有空闲席位。未完成的席位会阻止全量导出。在 `on_result` 内可调用 `team.snapshot(only=[name])` 更新该席位，其余沿用**上次正式提交**的数据。将席位、`account.snapshot()`、业务进度和已完成结果写入同一宿主事务。存在待审批操作还需单独保存其 `Checkpoint`，由原授权范围内的独占领取函数恢复。
- 恢复时先取得独占权限，调用一次 `SharedBudget.restore(usage, limit=cap)`，逐一以原 `scope`、当前授权和工具定义调用 `agent.session(shared=account, snapshot=row)`，最后构造新 `Team`。有 token 上限而请求用量未知时账户不可再支出。有活动时间上限的账户只允许静止时导出。正在运行的 Python 调用、传输连接、外部写入和进程内回执不会随快照复活。

## 示例的业务变化

完整源码可从 `git show d37267b:examples/werewolf.py` 与 `git show ae62f64:examples/werewolf.py` 读取。按 Python AST 类首尾行统计，`Save` 和 `Village` 合计 295 → 293 行，`Offline` 89 → 94 行，整个文件 545 → 548 行。去除空行及纯注释后为 491 → 493 行。新增的证据判断抵消了状态收敛。框架 `team.py` 311 → 441 行，新增开销主要是成员代次、在途投递、限流、部分存档与两个验权点的测试可观察语义。

- 裁判直接从 Team 读取存活者，删除单独维护的存活集合、出局同步函数及存档中的第二份名单。每个席位都独立绑定角色、临时视图与同一预算账户。暗票只更新已复核者，狼队密谈只更新两名参与者。公共事件更新所有活跃席位。SQLite 仍序列化整个状态行，局长受五日规则约束。
- 旧离线模型把“别人报了预言家”也算作说话人自报，还会把普通发言中的箭头读作正式选票。现仅接受裁判票型行和离线模板中明确的第一人称声明，多日累积投票与个人查验矛盾会改变怀疑对象和追问内容。真实模型自行解释发言，裁判只校验候选与发言规则。
- 存档 **v2** 保存本局实际发牌，绑定种子、运行模式和真实适配器的目标摘要。旧 v1 局须用创建它的版本完成，禁止把新策略当成旧局续演。数据库含角色与私人消息，必须由裁判独占保管。接管先加载可信状态，再以比较版本的写入确立新所有者。旧句柄不能重新加载并刷新自己的版本号。请求前先记账，进程丢失后可能重复推理，未确认成本不退回。
- `tests/test_werewolf.py` 用独立进程在首个狼队提议、第二条发言、第五张暗票和胜负写入后直接退出。续局与完整离线局核对公告、席位及账户。暗票中断时另有一次已扣费、未提交的推理，恢复后的调用数多 1。还覆盖超时、取消、非法目标、纠错、重复接管、交叉座位、旧版拒绝及推理中撤权。真实适配器单测仅替换传输，没有网络或付费请求。
- 回归初次运行中，种子 1 和 279 原有胜负断言因证据规则改变而失败。加入对伪造箭头、转述、重复投票与查验冲突的直接断言，保留这两个种子并增加种子 470 继续覆盖五日平局。另复现了模型结束后权限回调挂起和交付回调内立即退出导致整批异常，已补超时和同伴隔离回归。

| 离线种子 | 原胜方 / 调用 | 新胜方 / 调用 |
| --- | --- | --- |
| 1 | 狼人 / 30 | 好人 / 38 |
| 4 | 好人 / 49 | 好人 / 39 |
| 7 | 狼人 / 19 | 狼人 / 19 |
| 8 | 狼人 / 30 | 狼人 / 30 |
| 279 | 平局 / 82 | 狼人 / 72 |
| 470 | 平局 / 63 | 平局 / 63 |

不同策略的局长和字符量不得用于推断框架加速。固定策略的等价工作量比较以 `examples/measure_interaction.py` 校验相同完整公共记录为准。离线狼人杀不报告 token，不能从字符数推算。

## 补充基准

Windows CPython 3.10.19，独立解释器加载对应提交的源码。每批预先创建会话并广播一次 `notice`。计时仅包含 `collect`，1024 个成员各发 `ask`，每次回复 `ok`，输入 9,216 文本字符，离线报告共 1,024 个模拟 token。先预热 40 人，再做 3 次同规模采样，内存单独测一次。

| 指标 | d37267b | 7a290fd |
| --- | ---: | ---: |
| 三次总耗时 ms | 130.473 / 119.542 / 120.443 | 38.692 / 54.144 / 36.737 |
| 中位总耗时 ms | 120.443 | 38.692 |
| 按成员摊销 μs | 117.62 | 37.79 |
| 首次模型入口观察到的非根任务 | 1,024 | 4 |
| Python 分配峰值 B | 5,942,467 | 752,744 |
| 清理并 GC 后跟踪保留 B | 9,900 | 4,408 |
| 残留任务 | 0 | 0 |

峰值仅覆盖采样窗口内的 Python 分配，不含预建会话及底层运行库。收益主要来自不再为所有排队成员提前创建 Task，无法据此推算网络推理加速。未指定池时仍应由宿主限定同时提交量。

下表每轮 7 人广播与决策。保存为同步快照加紧凑 JSON 编码，恢复为解码加账户、会话和团队重建，均取 5 次中位数，不含磁盘。恢复逐席位核对完整消息。账户耗时和随机标识使再次运行的字节数可能略有变化。

| 每人轮数 | 实际累计输入字符 | 两版快照 B | 保存 ms | 恢复 ms |
| ---: | ---: | ---: | ---: | ---: |
| 40 | 62,580 | 58,566 | 0.705 → 0.636 | 1.174 → 1.051 |
| 400 | 6,169,800 | 560,047 | 8.537 → 7.493 | 12.801 → 13.336 |

完整快照仍随保留消息数线性增长，400 轮恢复本次约慢 4%。需要缩短同步区间时，适合只导出本次实际提交的席位并由宿主做事务更新。不要把异步写盘提前当作持久化成功。

将下方脚本保存到工作树外的 `repro.py`，分别运行 `python -I -X utf8 repro.py <对应 git archive 展开目录>`。

```python
import asyncio, gc, json, sys, tracemalloc
from pathlib import Path
from statistics import median
from time import perf_counter
root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root / "src"), str(root)]
from yawn_agent import Agent, Budget, Reply, SharedBudget, Team, WorkerPool
from examples.werewolf import Offline, Village

class Peer:
    calls = chars = tasks = 0
    async def complete(self, request):
        self.calls += 1
        if self.calls == 1:
            self.tasks = len(asyncio.all_tasks()) - 1
        self.chars += sum(len(m.text) for m in request.messages)
        await asyncio.sleep(0)
        return Reply("ok", tokens=1)

async def wave(n, trace=False):
    model = Peer()
    agent = Agent(model)
    prompts = {str(i): "ask" for i in range(n)}
    sessions = {k: agent.session(scope=k) for k in prompts}
    team = Team(sessions, pool=WorkerPool(lambda: (4, 1)))
    await team.tell("notice")
    if trace:
        gc.collect()
        tracemalloc.start()
    start = perf_counter()
    result = await team.collect(prompts)
    ms = 1000 * (perf_counter() - start)
    assert list(result) == list(prompts) and all(r.text == "ok" and r.tokens == 1 for r in result.values())
    assert model.calls == n and model.chars == n * 9
    del team, result, sessions
    await asyncio.sleep(0)
    assert len(asyncio.all_tasks()) == 1
    if trace:
        gc.collect()
        print("tasks, held, peak", model.tasks, *tracemalloc.get_traced_memory())
        tracemalloc.stop()
    return round(ms, 3)

def measure(fn):
    times = []
    for _ in range(5):
        t = perf_counter()
        result = fn()
        times.append((perf_counter() - t) * 1000)
    return round(median(times), 3), result

async def main():
    await wave(40)
    print("wall ms", [await wave(1024) for _ in range(3)])
    await wave(1024, True)
    model = Peer()
    agent = Agent(model)
    cap = Budget(rounds=2800)
    account = SharedBudget(cap)
    sessions = {k: agent.session(scope=k, shared=account) for k in "ABCDEFG"}
    team = Team(sessions, pool=WorkerPool(lambda: (4, 1)))
    def dump():
        seats = team.snapshot() if hasattr(team, "snapshot") else {k: s.snapshot() for k, s in sessions.items()}
        return json.dumps([account.snapshot(), seats], separators=(",", ":"))
    def restore():
        usage, seats = json.loads(blob)
        shared = SharedBudget.restore(usage, limit=cap)
        return Team({k: agent.session(scope=k, shared=shared, snapshot=s) for k, s in seats.items()})
    for t in range(1, 401):
        await team.tell("notice")
        results = await team.collect({k: "ask" for k in sessions})
        assert all(r.text == "ok" for r in results.values())
        if t in (40, 400):
            save_ms, blob = measure(dump)
            load_ms, fresh = measure(restore)
            assert all(fresh[k].messages == s.messages for k, s in sessions.items())
            assert account.tokens == model.calls == 7 * t
            print(t, model.chars, len(blob.encode()), save_ms, load_ms)
    for seed in (1, 4, 7, 8, 279, 470):
        game = Village(Offline(seed), seed, lambda _: None)
        winner = await game.play()
        print(seed, winner, game.budget.rounds)
asyncio.run(main())

```

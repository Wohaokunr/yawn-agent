# Team 的决定何时算数

## 从输入回执到业务接受

一次决定涉及三个不同主体。模型消费输入，Team 管理该成员的记忆，宿主决定是否接受及交付。框架无法从模型完成推断外部收件人已收到答案。

| 观察点 | 本轮能确认的事实 |
| --- | --- |
| `await team.tell(text, to=[key])` | 空闲成员立刻追加不可变消息，受历史上限约束。在途成员才返回 `Receipt`，初始为 `pending`。等待审批或有待确认草稿时整次广播拒绝，队满抛 `asyncio.QueueFull`。 |
| `in_context` | 已注入候选上下文。窗口不足、取消或撤权都可能使模型没收到输入。 |
| `processed` | 该轮回复已通过运行时消费检查。后续结构校验、业务验收仍可能失败。没有消费的输入在运行结束时变为 `unconsumed`。 |
| 运行的 `end` 事件 | 结束推理。成功的成员只保留当前轮消息增量，正式历史不含草稿。普通单会话 `run()` 仍在返回前提交。 |
| `on_result(key, result)` | 完成该成员的授权复核后，同步试提交。回调可调用 `team.snapshot(only=[key])`，此时看见接受后的快照，传入的 `result.committed` 仍为假。失败也通知，先检查 `reason`。 |
| 回调返回 `None` 或 `True` | 接受成功决定。仅在已经取得实际外部交付凭据后返回 `True`，这会给原席位已消费的回执标记 `delivered`。 |
| 回调返回 `False` | 明确拒绝，撤销当前席位的历史追加，返回去敏的 `rejected`。同步异常也撤销这次追加，取消并等待其他成员，原异常继续抛出。外部写入无法撤回。 |
| `collect` 汇总 | 再次检查发布权限和席位代次。未设回调时，在这次复核后提交成功成员。已由回调接受但不再能发布的决定保留 `committed=True`，正文、工具参数和结构值被隐藏。 |

**迁移时检查所有返回布尔值的回调。** 从 rc3 升级时，`False` 的含义已改为拒绝。若已经接受决定且未对外投递，返回 `None`。直接会话的交付使用 `await run.mark_delivered(result)`。回执属于进程内的一次运行，持久消费游标由宿主记录。

### 失败后先看提交和费用

- `committed=True` 只说明会话曾接受该轮。之后退出或清空仍会擦除本地历史。汇总返回 `timeout` 或 `revoked` 也可能已有持久业务结果，应先读业务记录。
- `committed=False` 时先查 `session.checkpoint` 和 `session.uncertain`。已完成写操作但决定未接受时保留不含最终回答的恢复点。撤权、退出或清空后仅保留可对账的脱敏凭据。不能把隐藏正文、没有最终回答或 `writes=()` 当作没有副作用。
- 超时、撤权与模型错误保留已知的 `task_id`、轮次、派发次数和模型用量。进入模型前未获得席位的任务没有运行 ID。模型未报告用量时不估算 token。回调抛出异常后没有汇总返回值，持久记录需由宿主检查。
- 第一段超时覆盖排队、执行及回调前复核。其绝对期限传到当次运行的派发和审批发布处，已按时交出的审批继续按原预算恢复。汇总整批共享另一个等长窗口。复核函数捕获取消后迟到的 `True` 也会被拒绝。同步回调不能被安全抢占，取消清理与事务耗时可能超出两个窗口。
- 有历史淘汰且设置了回调时，回调期间临时保留原有受限历史的引用列表，以便撤销淘汰。无限历史只记追加前长度。所有等待汇总的成员会占用当轮增量的内存。

rc3 复查脚本用“正式历史非空”触发阻塞。现在未接受回答不会进入正式历史，原触发条件不再成立。`tests/test_team.py` 在 `end` 后直接阻塞授权，覆盖有无回调、吞掉取消返回成功、业务拒绝、回调异常、已完成写入的恢复、同名重入和最终复核超时。模型实际请求一次、消耗 2 token 的案例在 rc3 返回零轮、用量未知、历史两条，本轮返回一轮、2 token、非空任务 ID、零条未接受历史。重试的模型输入只有本次请求。

## 长期协作的边界

同一席位的 `collect` 需要顺序等待。退出会取消正在等待外部池槽或复核的工作，运行中沿用撤权控制。重新加入须显式绑定空闲、可授权的会话，旧任务不能转移给同名替代者。已经进入回调的宿主也应核对原席位的身份。不要同时通过多个 Team 或直接调同一会话抢跑排队中的决定。

`WorkerPool(lambda: (4, 1), max_waiting=32)` 最多允许 32 个额外等待者。零表示不能排队，默认不另外限制等待者。可立即执行的其他键不会被某个饱和键阻塞。直接使用 `slot()` 时满载抛 `asyncio.QueueFull`，Team 将池拒绝映射到单个成员的 `queue_full`。一批只开与初始总容量相称的工作协程，输入和输出仍随提交人数增长。无池时由宿主控制批量。

共享资料建议由宿主管理一个版本及各成员可见范围。用 `context=lambda key: ...` 提供本次临时视图，避免每轮把同一份材料写入成员历史。新成员从当前版本获得必要背景。长文档在宿主提取各自有权看到的片段，变更后用 `tell` 通知或在下次请求刷新。成员读到旧资料后，宿主应在同步提交事务内比较读取版本和权限，冲突返回 `False`。异步 `current` 调用无法锁住远端授权状态。

以业务任务 ID 作为持久去重键，另存框架 `task_id` 用于审计。写入决定、消费游标、共享账户和 `team.snapshot(only=[key])` 应在同一事务中完成。其余席位沿用最近一次正式提交。不能用整个未决团队当作一次完成的快照。恢复时只创建一次共享账户，逐席位重绑原 `scope`、当前工具和守卫，再提交未决任务。等待审批的检查点要单独保管，不能把快照视为恢复授权。

## 狼人杀的恢复协议

`examples/werewolf.py` 的 v3 私有存档将游戏进度和账本放在 `game` 表，独立会话放在 `seats` 表。加载使用一次 SQLite 读事务。写入时先在同一事务内按版本比较并更新，再只替换变动席位，公共公告则更新全部存活者。移除了裁判的 `self.saved` 整份会话副本。若版本、规则指纹、种子、离线或在线模式、模型目标摘要不符，拒绝接管。v2 局请使用 rc3 完成。自定义模型配置中影响决策的部分需由宿主纳入 `destination`。规则代码变更仍须主动更新存档版本。

夜间动作、发言、暗票共用同步 `record`。狼队提议随第二名狼的决定持久化，未决时从第一名狼的正式决定重建。发言和上次公报的收件席位同事务写入，`moves` 保留已接受但尚未写入所有收件历史的发言。接管时补发给席位，不再推理或重复打印。控制台打印不参与事务，写库后、打印前断电可能漏掉这一行，完整公告仍在存档。模型请求之前先记账，模型完成而事务未提交时恢复可能重做推理，不退还已花额度。

`tests/test_werewolf.py` 在发言提交两侧注入异常，逐条比较恢复后各席位的历史。提交前中断允许多一次请求，提交后中断不重复推理，旧实例即使收到延迟报错也不能覆盖已经写入的决定。另有真实子进程在狼队提议、讨论、第五张暗票及游戏结束时强制退出。重复接管、不同规则、重复座位、模型目标不符、隐私视图、票型和查验矛盾对策略的影响也有离线检查。推理适配器用替代传输验证，不访问付费服务。

## 同一环境的成本

Windows CPython 3.10.19，每版四个独立解释器，各预热后计时三次。表内为各 12 个样本的中位数，内存另测四次。原始记录见 [team-rc4-samples.json](../../performance/data/team-rc4-samples.json)。本节对应固定源码提交，后续其他模块的修改以总报告为准。

| 指标 | rc3 `a7bd788` | 暂存初版 `0c02172` | `d480083` |
| --- | ---: | ---: | ---: |
| 离线种子 7，无存档整局 ms | 3.6145 | 4.689 | 4.3825 |
| 同局，含创建 SQLite 与存档 ms | 142.8225 | 164.0645 | 155.8465 |
| 局末读取并接管 ms | 4.0225 | 4.606 | 4.054 |
| 存档写事务数 | 46 | 46 | 46 |
| 累计提交席位行 | 159 | 93 | 93 |
| 紧凑编码席位字节 | 223,020 | 124,282 | 124,282 |
| 局末数据库字节 | 20,480 | 28,672 | 28,672 |
| 1,024 席位一次收集 ms | 39.9385 | 45.9605 | 41.8785 |
| 收集阶段 Python 峰值 B | 749,560 | 953,008 | 812,632 |
| 回收后跟踪保留 B | 976 | 976 | 496 |
| 回收后 AgentRun、额外 Task | 0、0 | 0、0 | 0、0 |

种子 7 三版均为狼人获胜，19 次推理、14,366 个文本字符，逐请求角色与正文序列以及完整公共记录的 SHA-256 一致。离线玩家未报告 token。席位编码减少 44.3%，分表后数据库增大 40%。无存档慢 21.2%，含存档慢 9.1%，单机 I/O 波动明显。同步写会占用事件循环，不适合大规模并发在线对局。

多成员样本先广播一次，四个工作协程各自取任务。共 1,024 次模型调用，9,216 输入字符，1,024 个模拟 token，全部收到 `ok`。收集时间比 rc3 多 4.9%，峰值多 8.4%。取消一次重复的暂存结果复制，并在有序发布时及时释放原结果后，峰值从中间版本减少约 140 KB。测量从创建好会话并广播之后开始。它不包含系统内存、宿主事先保存的会话或网络服务开销。

按源码行数，`team.py` 从 441 行增至 595 行，`Save` 和 `Village` 合计从 293 行增至 335 行。成本包括等待容量、席位归属与取消、消息暂存、回调回滚、脱敏和分表事务。原先跨轮保存的整套席位副本已删除。新 `_Seat` 只在批次内保存身份、代次、当前工作协程和快照是否待定。它不保留完整运行或另一份历史。

### 复现

从三个提交分别将 `src` 与 `examples/werewolf.py` 导出至工作树外以短提交号命名的目录。例如 `git archive -o a7bd788.tar a7bd788 src examples/werewolf.py` 后解压至空目录 `a7bd788`。在这些目录的共同父目录将下段保存为 `sample.py`，用 `python -I -B -X utf8 sample.py` 运行。样本 `inputs` 是输入和公告摘要，`storage` 依次为写次数、席位行、编码字节、数据库字节。每组 `ms` 依次为无存档整局、含存档整局、局末接管、1,024 人收集。额外席位编码只用于不计时的检查。

```python
import asyncio, gc, hashlib, json, subprocess, sys, tempfile, time, tracemalloc
from pathlib import Path

if len(sys.argv) == 1:
    runs = []
    for tag in ("a7bd788", "0c02172", "d480083", "d480083", "0c02172", "a7bd788") * 2:
        row = json.loads(subprocess.check_output(
            [sys.executable, "-I", "-X", "utf8", "-B", __file__, tag]
        ))
        assert not runs or row["inputs"] == runs[0]["inputs"]
        runs.append(row)
    print(json.dumps(runs, ensure_ascii=False, indent=2))
    sys.exit()

root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root / "src"), str(root)]
from yawn_agent import Agent, AgentRun, Budget, SharedBudget, Team, WorkerPool, Reply
from examples.werewolf import Offline, Village, Save

def ms(t):
    return round((time.perf_counter() - t) * 1000, 3)

def count_runs():
    return sum(isinstance(o, AgentRun) for o in gc.get_objects())

class Player(Offline):
    calls = chars = 0
    def __init__(self):
        super().__init__(7)
        self.digest = hashlib.sha256()
    async def complete(self, req):
        self.calls += 1
        self.chars += sum(len(m.text) for m in req.messages)
        self.digest.update(json.dumps([(m.role, m.text) for m in req.messages], ensure_ascii=False).encode())
        return await super().complete(req)

class Store(Save):
    written = rows = size = 0
    def write(self, account, state=None):
        if state:
            self.rows += len(state["seats"])
            self.size += len(json.dumps(state["seats"], ensure_ascii=False, separators=(",", ":")).encode())
        self.written += 1
        return super().write(account, state)

async def play(saved, inspect=False):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "game.db"
        t = time.perf_counter()
        model = Player()
        db = (Store if inspect else Save)(path) if saved else None
        game = Village(model, 7, lambda _: None, save=db)
        assert await game.play() == "狼人"
        elapsed = ms(t)
        assert model.calls == game.budget.rounds == 19 and model.chars == 14366
        hashes = [model.digest.hexdigest(), hashlib.sha256(str(game.public).encode()).hexdigest()]
        if inspect:
            return hashes, [db.written, db.rows, db.size, path.stat().st_size]
        if not saved:
            return elapsed
        t = time.perf_counter()
        fresh = Village(model, 7, lambda _: None, save=Save(path, resume=True), resume=True)
        restored = ms(t)
        assert await fresh.play() == "狼人" and fresh.public == game.public and model.calls == 19
        return [elapsed, restored]

class Peer:
    tasks = calls = chars = 0
    async def complete(self, req):
        self.calls += 1
        self.chars += sum(len(m.text) for m in req.messages)
        await asyncio.sleep(0)
        if not self.tasks:
            self.tasks = len(asyncio.all_tasks()) - 1
        return Reply("ok", tokens=1)

async def wave(trace=False):
    model = Peer()
    prompts = {str(i): "ask" for i in range(1024)}
    team = Team({k: Agent(model).session(scope=k) for k in prompts}, pool=WorkerPool(lambda: (4, 1)))
    await team.tell("notice")
    if trace:
        gc.collect()
        tracemalloc.start()
    t = time.perf_counter()
    replies = await team.collect(prompts)
    elapsed = ms(t)
    assert list(replies) == list(prompts)
    assert all(r.text == "ok" and r.tokens == 1 and len(team[k].messages) == 3 for k, r in replies.items())
    assert (model.calls, model.chars, model.tasks) == (1024, 9216, 4)
    return elapsed

async def main():
    hashes, storage = await play(True, inspect=True)
    await play(False)
    await wave()
    samples = [[await play(False), *await play(True), await wave()] for _ in range(3)]
    await wave(True)
    await asyncio.sleep(0)
    gc.collect()
    held, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    runs, tasks = count_runs(), len(asyncio.all_tasks()) - 1
    assert runs == tasks == 0
    print(json.dumps(dict(commit=sys.argv[1], python=sys.version.split()[0], inputs=hashes,
        storage=storage, ms=samples, wave_bytes=[peak, held], residual=[runs, tasks])))

asyncio.run(main())
```

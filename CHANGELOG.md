# Changelog

## [0.7.0rc10](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc10) · 预发布版

- `Agent`、`Team` 和 `Simulation` 直接接受 `Route`。官方推理集成迁入 `yawn_agent.integrations.inference`，安装选项改用 `yawn-agent[inference]`。核心仍无运行依赖，MCP 独立发布。
- `Agent.run`、`AgentSession.run` 和 `turn` 接受异步 `on_text`。任务级复用连接，取消或挂起时收尾，宿主借出的资源保持打开。
- **行为变更**：`Simulation.run(n)` 只推进并返回 `None`。需要完整研究记录时显式调用 `snapshot()`。居民只在需要决策时创建短任务。
- 对跨进程恢复所需的稳定工具版本给出具名提示。校验、审批、回执和未知写入对账保持有效。线程名额和共享计量不再留住上一次已结束的事件循环。
- [迁移清单](docs/releases/migration-rc10.md) · [调用与性能对照](docs/performance/routes-rc10.md) · [中文指南](docs/guide/README.md)

## [0.7.0rc9](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc9) · 预发布版

- `WorkerPool.map` 处理有序并发，`SessionGroup` 收集已有会话的决定，`Team` 描述有负责人的协作。通信范围和工具上限跟随团队，允许同一份定义在不同团队隔离使用。
- `agent.session()` 返回已绑定的会话。直接管理历史的宿主使用 `SessionState`。任务身份在领取时确立，恢复、撤权和对账以后可读取 `recovery`。见[迁移示例](docs/releases/0.7.0rc9/migration.md)。
- 统一两种账本的额度规则和工具批次的恢复位置。中断清理、异步授权、审批后的写入封存及委派返回都保留相应的执行事实和身份边界。

## 0.7.0rc8 · 本地候选

- 增加 [Simulation](docs/api/simulation.md)，复用已有模型执行、工具和团队收集，按世界时步处理局部观察、持续行动、延迟消息、预算和录制重放。
- 新增[林地对照实验](docs/guide/town.md)，默认离线。

## [0.7.0rc7](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7) · 预发布版

- 新增 [TeamSession 与自主协作](docs/releases/team-migration.md)，支持按成员配置通信范围、嵌套委派和独立接纳。
- 会话负责领取、提交和封存检查点。运行时增量按执行作用域释放，模型请求、批次和审批恢复使用同一份累计计量。
- 新提案通过预检后才进入恢复范围。切换工具组清除读引用，复核写凭据期间失权会停止恢复，已接管的外部事实保留供对账。
- 取消与撤权交错时保留两个回执，避免再次取消打断清理。父级授权逐层核实，单槽嵌套调度保留原席位身份。
- 删除 `Window.dropped` 和独立的 `Checkpoint.respond`。检查点继续使用格式 3。见[迁移说明](docs/releases/0.7.0rc7/migration.md)。

## 0.7.0rc6 · 本地候选

- 分开静态定义、会话预留和运行控制。预算模块统一余额及请求计量，批次持有提案对应的工具目录。
- 审批、投影及保存回调只以 `None` 表示缺省。关闭流或取消成员收集时先停止新的派发。按可用名额调度同键积压。
- 检查点升级为格式 3，保存原始提案位置。外部结果在投影前复核，纠偏后重新确认未执行的本地写入。详见[升级顺序](docs/releases/0.7.0rc6/migration.md)。

## 0.7.0rc5

- Claim submitted answers before any interruptible recovery work. Checkpoint format 2 retains the unprocessed batch, protects raw external results and accounts for noncontiguous parallel starts.
- Report live recovery actions, cumulative known usage, structured validation failures and run IDs. Share repeat handling across serial and parallel tools.
- Support configured tool decorators and asynchronous result projections. Join file writers on cancellation. Recheck delayed stream delivery.
- Reserve queued members across teams, protect current notices and fence replaced Werewolf saves with format v4. Bound formatting of native chat windows.
- Use adapter 0.7.0rc3 and yawn-inference 0.1.14 for partial retry accounting. See [migration](docs/releases/0.7.0rc5/migration.md) and [engineering review](docs/releases/0.7.0rc5/review.md).

## 0.7.0rc4 — local candidate

- Recheck local and shared offers at model and tool admission. Settle known costs even on a late refusal. Time spent in validation and approval counts.
- Give each tool batch its own settled prefix and unresolved suffix. Preserve only reconciliation data when write access is revoked. Session.uncertain now exposes the operation receipt.
- Stage independent team decisions. A synchronous on_result can reject by returning False. WorkerPool supports a waiting limit. The referee persists changed seats in save format v3.
- Select indexed mixed turns without scanning old tool exchanges. Keep full processing for summaries, incomplete histories and explicit edits.
- Replace after_batch and extend_rounds with one replay transaction. Move read invalidation to the active round. See [API changes](docs/releases/0.7.0rc4/migration.md), [architecture](docs/releases/0.7.0rc4/architecture.md) and [measurements](docs/performance/performance-rc4.md).

## 0.7.0rc3 — local candidate

- Append committed rows once, index cumulative sizes compactly and select ordinary text windows before building the request. Keep full validation for complex history.
- Share batch preparation, replay and metering on resume. Expire retained callbacks, recheck final authority and reject malformed recovery data before claiming. Uncertain writes block clear and require an operation ID and verified outcome.
- Pass a dataclass directly for typed turns. AgentResult accepts only its text positionally and derives exhausted from reason. Prepared hosts can require replayed evidence through settled_tools.
- Team supports joining, steering active seats, bounded pooled collection, explicit delivery receipts and partial snapshots. Join already-stopping tasks with cancel_and_join(pending=...). Werewolf uses save format v2 and cumulative ballot evidence.
- See [migration](docs/releases/0.7.0rc3/migration.md) and [measurements](docs/performance/performance-rc3.md). The matching host uses inference 0.1.12 and the unchanged 0.7.0rc1 adapter.

## 0.7.0rc2 — local candidate

- Add typed per-turn outputs, request-only context, narrower limits and approved field-specific repairs. Suppress unvalidated streaming drafts.
- Collect independent private decisions with Team. Keep the existing session, pool, cancellation and run mechanisms. Restore scoped histories and shared consumption from one host transaction.
- Drop repeated history normalization, schema construction and JSON round trips. Check constructed types, expire retry access, keep token metering outside context preparation and join blocking work on cancellation.
- The referee example now checkpoints partial secret ballots and debits before inference. The adapter and inference protocol are unchanged. Old checkpoints with structured contracts need to finish under the original runtime. Bound sessions reject reconfiguration through a separate AgentRun. Use turn() for advanced controls.

## 0.7.0rc1 — local candidate

- Prepare context before charging an inference round. Separate transport attempts, proposals, dispatches, replay hits and usage. Drain children before releasing timed runs.
- Add durable pre-dispatch claims and verified recovery. This release requires snapshot format 1. Finish or reconcile 0.6 tasks before upgrading.
- Add typed tools and deliverables, exact tool selection, per-tool confirmation, bounded thread execution, progress and delivery acknowledgement. Optional Results stores long texts outside checkpoints.
- Validate recovery, log investigation and team review offline with examples/evaluate.py. Install the separate MCP package only for trusted local processes.

## 0.6.0 — local candidate

- Separate task, run, provider call and write identities. Preserve write outcomes across projection, model, cancellation and commit failures. Resolve unknown operations explicitly before recovery.
- Add bound sessions, inference-only recovery, scoped receipts, injected ToolContext and normalized function defaults. Existing explicit runs and prepared plans share the same engine.
- Limit retained history and independent reads, invalidate stale native replay, carry usage through failures and meter active task time. Reserve the last shared round after authorization.
- Apply stream backpressure and recheck authorization before dispatch and commit. Preserve completed team results on sibling failure.
- Migrate checkpoints and integrations as described in README.md. Legacy snapshots need resolution before upgrade.

## 0.5.0 — local candidate

- Bind typed functions and scoped tool groups to the same validation pass as prepared plans and previews. Show raw intent separately from static checks and live permission.
- Run contiguous independent reads in order around serial writes. Stop identical failures and cache loops, block unverified writes and drain cancelled children.
- Add scoped in-flight inputs, confirmation and external result receipts, data-only checkpoints, context windows, usage breakdowns and shared task budgets.
- Stream events from one run and provide an offline file organizer in examples/organize.py. Existing Agent, AgentSession, RunPlan and explicit ToolSpec usage remains supported.

## 0.4.5 — local candidate

Add read-only turn previews, explicit control tools at the call limit, a shared worker pool and argument normalization for prepared plans. Settle only completed calls on partial permission denial and discard the pending exchange if session access is revoked.

## 0.4.4 — local candidate

Honor tool closure during a batch and settle only the replayed prefix. Keep shared history intact during compaction and allow fresh reads for shortened results.

## 0.4.3 — local candidate

Count tool arguments in context compaction while preserving original calls and recent outputs.

## 0.4.2 — local candidate

Carry per-run authorization into typed model requests and discard pending history when the model reports revocation.

## 0.4.1 — local candidate

Opt-in isolated session continuations including final answers. Run explicitly independent typed tool batches concurrently in request order.

## 0.4.0 — local candidate

AgentRun owns the loop and its budgets. Migrate AgentEngine callers to RunPlan. AgentRound carries the live access check for queued requests. WriteLedger coordinates in-flight and settled effects using a single immutable key.

## 0.3.0 — local candidate

Unify prepared and typed sessions in AgentRun with batch repair, terminal tools, live authorization, repeatable reads and trace callbacks. Add context windows and dependency scheduling.

## 0.2.0 — local candidate

Add per-run tool visibility, live revocation checks, optional text streaming, schema validation, run-level tool limits and usage totals. Reject nonfinite numbers, incomplete batches and empty final replies. Keep provider continuations local to one run.

## 0.1.0 — local candidate

Initial extraction. Asynchronous agent runs, tool orchestration and model ports.

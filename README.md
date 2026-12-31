# yawn-agent

**0.7.0rc8 · 本地候选** · **[0.7.0rc7 · 公开预发布版](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7)** · [中文项目文档](docs/README.md) · [API 参考](docs/api/README.md) · [中文使用指南](docs/guide/README.md) · [API 与迁移说明](docs/releases/0.7.0rc7/migration.md)

YawnAgent 使用 Python 标准库执行异步模型请求、工具调用和可恢复会话。一次普通对话只需 `result = await Agent(model).session().run("你好")`。连续交互或需要恢复时，请保留同一个会话。

本版沿用检查点格式 3。会话领取任务，批次结算工具，预算账本记录消耗。原生宿主用 `Window.start` 统计裁剪，待答通过 `session.resume(answers)` 接管。参见[迁移说明](docs/releases/0.7.0rc7/migration.md)与[执行时序](docs/architecture/lifecycle.md)。

## 在同一世界生活

[小镇实验](docs/guide/town.md)演示 32 名居民在同一个林地里做决定。只把局部观察交给模型，按时步一起结算。安装当前源码后执行 `python examples/town.py --seeds 42 --steps 96`，离线生成两组可重放的实验日志。已有负责人和交付目标的协作继续使用 Team。

## 从源码运行自主协作

在仓库根目录执行 `uv venv .venv` 和 `uv pip install .`，然后运行 `.venv\Scripts\python.exe examples\level.py`。无需密钥。用 [通知审稿](examples/editorial.py) 看一个更短的例子。

```python
from yawn_agent import Agent, Team

async def review(model, lookup, goal):
    source = Agent(name="资料员", tools=[lookup], instructions="核对来源。", peers=[])
    writer = Agent(name="作者", instructions="写作并按意见修订。", peers=[source.name])
    editor = Agent(name="编辑", instructions="审稿并验收。", peers=[writer.name])
    team = Team(model=model, members=[editor, writer, source], leader=editor)
    return await team.run(goal)
```

`lookup` 是用 `@tool` 注册的业务工具。模型可以请求一人或多人协助。每次 `team.run` 隔离会话，显式复用 `team.session()` 才延续历史。业务规则可用 `check` 和 `Structured` 验收。[快速上手](docs/guide/README.md#第一支团队) · [团队 API](docs/api/team.md) · [从 rc5 迁移](docs/releases/team-migration.md)。自主协作入口已包含在 rc7 核心包中。

Implement `async complete(request: ModelRequest) -> Reply` and reuse one `Agent` across independent sessions. Bind one conversation with `session = agent.session()` and use `await session.run("Hello")` for each new task. `session.turn()` creates an addressable single-use `AgentRun` for streaming, steering and delegation. Explicit `AgentRun(agent, session)` remains supported. A session accepts only one active run and commits history only after a successful final answer. Use a separate session per identity and visibility scope. Tool results remain in history. Provider continuations are discarded on commit by default. Only use `AgentSession(retain_continuations=True)` for a trusted, isolated in-memory conversation that needs opaque state across turns. Never serialize those messages or reuse that session across identities.

## One offline turn

Python 3.10 or later. Save the snippet as a script and run it after installing the core wheel.

```python
import asyncio
from yawn_agent import Agent, Reply

class Echo:
    async def complete(self, request):
        return Reply(request.messages[-1].text)

session = Agent(Echo()).session()
print(asyncio.run(session.run("hello")).text)
```

For a typed answer pass a trusted dataclass as `output=Answer` to Agent or a single turn. Add `Structured(Answer, validate=...)` for business rules. See the [API audit and migration guide](docs/releases/0.7.0rc7/migration.md) and [team ownership and recovery](docs/releases/0.7.0rc4/team.md).

## Typed turns and independent members · 0.7.0rc7

Run this offline after installing the core wheel.

```python
import asyncio
from dataclasses import dataclass
from yawn_agent import Agent, Budget, Message, Reply, SharedBudget, Structured, Team

@dataclass
class Choice:
    target: int

class Local:
    async def complete(self, request):
        return Reply('{"target":2}')

async def main():
    account = SharedBudget(Budget(rounds=5))
    agent = Agent(Local())
    team = Team({k: agent.session(scope=k, shared=account) for k in ("a", "b")})
    vote = Structured(Choice, validate=lambda c: c.target in {1, 2} or "eligible",
                      rules={"eligible": ("$.target", "Choose an eligible number.")})
    await team.tell("Round one")
    await team.tell("Private note", to=["a"])
    replies = await team.collect({"a": "Choose", "b": "Choose"}, output=vote)
    print([r.require().target for r in replies.values()])
    answer = await team["a"].run("Reconsider", output=vote, budget=Budget(rounds=1),
                                 context=(Message("user", "Candidates 1, 2"),))
    print(answer.require().target)

asyncio.run(main())
```

- `session.run` and `session.turn` accept the same per-turn `output`, `context`, `budget` and `allowed_tools`. Extra context follows the definition's context on each request. It never enters the committed transcript or checkpoint. A model can still repeat it in its reply. Use only data this owner may see. Tool grants and all budget dimensions intersect the bound limits. A supplied output contract replaces the default for this turn. Keep authorization in live host checks.
- `Structured(T)` yields `AgentResult[T]`. Read `value` as `T | None` or call `require()` for `T` with a `ModelError` on missing output. Validators may return True, False or an approved rule key. Each key maps to a static (field path, safe hint) pair supplied by the host. Unrecognized codes and rejected values stay out of prompts. Repairs carry only the latest diagnostic, disable tools and share the original limits. Structured turns suppress provisional text deltas.
- Call a member directly for ordered speech. `team.tell(text, to=[...])` appends an approved user message to idle recipients. For active recipients it steers a note and returns their receipts. Omitting recipients broadcasts to current members. Add an idle session with `team.join(name, session)`. Overlapping requests for the same seat are rejected. `team.collect` takes one private prompt per named member. Its output can be a single contract or a function of the name. Supply per-member temporary messages with `context=name_to_messages`. Use `timeout` for the queue plus execution and a shared WorkerPool to control concurrency. A synchronous `on_result(name, result)` can commit each finished decision. Return None to accept, False to reject and roll back the append, or True to accept and acknowledge actual delivery. Inspect `reason`, `phase` and `committed` before retrying. A failed final access check can hide an already accepted decision. Set `WorkerPool(..., max_waiting=32)` to bound extra waiters. Final access checks across the group share a second timeout window of the same length. Allow time for cleanup as well. Results return in input order. Model failures and timeouts are classified per member. Parent cancellation or an unexpected exception drains the group. `team.leave(name)` revokes active work and excludes queued work. The host decides what to disclose, rechecks authority before publishing and owns settlement. Keep event sinks and tool caches private to the corresponding owners.
- `run_blocking(fn, *args)` runs synchronous work in a thread and waits for cleanup even when cancelled. Limit blocking I/O at its source. `cancel_and_join(tasks)` drains asynchronous child tasks while preserving parent cancellation.

### Recover a group

Use `team.snapshot()` for idle members with distinct nonempty scopes and `account.snapshot()` for their shared meter. Inside on_result use `team.snapshot(only=[name])` to update just that committed seat. These are detached, private JSON-compatible records. Save them atomically with the host phase, membership, public log and completed decisions. If a session is parked, also save `session.checkpoint.dumps(accept)` and restore it through `Checkpoint.load(source, claim)`. A pending ID must match. Claims, access control, integrity, expiry, storage encryption and preventing rollback belong to the host.

After an exclusive claim, call `SharedBudget.restore(data, limit=todays_limit)` once. Pass this same instance to each `agent.session(scope=scope, shared=meter, snapshot=record, current=check)`, rebinding the original guard kinds and current tool versions. Rebind the output and context with `session.turn(...).resume(...)` for configured tasks. Shape and guard checks cannot verify the meaning of a callback. Use live, versioned authority. An unsettled request leaves token usage unknown and blocks further token-capped inference. Time-capped accounts require all active runs to settle before snapshotting. An in-process child still needs its original parent. External writes need independent target evidence.

## Interruptions and retries

Inspect `session.recovery` after the run exits. Resolve an uncertain write at its destination before resuming. Answer `redeliver` by resubmitting the same external result under its original pending ID. The operation already happened. Store external replies in the host transaction before submitting them. For an ordinary `resume`, send only outstanding answers. The framework revalidates tool selection, binding and permission before using them. A checkpoint records progress, never authority.

Use `result.completed` for a final answer and `result.committed` for conversation history. A delivery acknowledgement is separate. A task keeps its ID across runs. Replace its cumulative usage by task ID instead of summing snapshots. When `tokens` is unknown, `reported_tokens` preserves the known lower bound. A token cap still blocks additional requests.

Use `@tool(writes=True, version="1")` to configure a declaration or `tool(existing_function, writes=True, version="1")` to keep the original callable. Large `Results.project` writes are asynchronous. Finish older checkpoints with the original wheels before switching. See the [migration guide](docs/releases/0.7.0rc7/migration.md).

## Small applications

```python
from yawn_agent import Agent, Budget, tool

@tool
def add(a: int, b: int = 1) -> int:
    """Add two integers."""
    return a + b

async def answer(model):
    agent = Agent(model, (add,), instructions="Use the calculator.",
                  budget=Budget(rounds=4, max_output_tokens=256))
    session = agent.session(history_chars=32768)
    return (await session.run("14 + 28")).text
```

Run [the complete file organizer](examples/organize.py) with `python -I examples/organize.py` after installing the wheel. The example uses a temporary directory, an offline model, a read-only delegate, an atomic host claim, a simulated approval and a disconnect after the file move. [Roundtable](examples/roundtable.py) runs a multi-turn discussion. Pass `--research` to share only an authorized research result with a writer. [The calculator](examples/calculator.py) shows the explicit schema API. An optional adapter, [InferenceModel](integrations/yawn-agent-inference/README.md), connects real providers.

[Seven-seat Werewolf](examples/werewolf.py) demonstrates private sessions, changing legal targets, hidden votes and a shared game budget. Run `python -I -X utf8 examples/werewolf.py --seed 7` for a deterministic offline match. Try seeds 4 and 470 for a village win and a draw. For model play, install the inference adapter, set `YAWN_DEMO_MODEL`, `YAWN_DEMO_URL` and `YAWN_DEMO_KEY`, then add `--live`. One match allows up to 120 model calls including repairs. The configured provider receives the private requests for every seat. Only public statements, complete ballots, eliminations and the final reveal go to the spectator console. For a private SQLite save, run the two commands below from the repository root. Pick an unused path, store it in a private directory and never distribute the database. It contains the referee's secrets in plaintext. Resume with the same seed, model mode and destination. Save format v4 checks the save generation and revision, pins the deal and saves changed seats in the same transaction as the decision. Finish older games with the original version. A timeout, cancellation or interrupted process leaves uncommitted decisions pending. Every dispatched inference is charged before the provider receives it.

```powershell
python -I -X utf8 examples/werewolf.py --seed 7 --save match.db --pause-after 1
python -I -X utf8 examples/werewolf.py --seed 7 --resume match.db
```

See the [research notes](docs/research/frameworks.md) and [reproducible measurements](docs/performance/performance-rc4.md).

- `tool(fn)` accepts synchronous or asynchronous trusted functions with named scalar, homogeneous Literal or list arguments. Synchronous code runs on the event loop by default. Bind private resources with a closure. `Annotated[int, "Page number"]` supplies a description. The same static pass fills immutable function defaults before review and dispatch, retaining the original call. An optional parameter annotated `ToolContext` receives task, run and operation IDs at dispatch and is excluded from the schema. For writes, forward `ctx.operation_id` as an idempotency key where the destination supports it. Return a JSON-compatible value, text or a `ToolOutput`. For richer schemas use ToolSpec. `tool(fn, group="files").restrict(path=["notes.txt"])` narrows both the visible schema and actual validator.
- `run.discover()` returns metadata. `run.activate("files")` changes optional groups in registration order for the next request. `allowed_tools` is the outer ceiling. The async `permit(call)` checks individual dispatches. The async `current()` checks live session access. Models should check `request.current` again after queueing and on every retry. Pass the actual permission source, never model-generated summaries.
- `parallel_safe=True` promises independent, read-only, nonterminal operations. Only adjacent safe reads overlap, up to `ToolLimits(parallel=4)` by default. Writes, prepared plans, projection, caches and permission checks keep dispatch serial. Return ToolOutput for explicit status, retryability and early termination. A third identical failure, denial or cached read forces wrap-up. Retryable failures and fresh successful reads reset that streak.
- Mark side effects with `writes=True`. A later round of the same task cannot replay a settled operation by changing the model call ID. Separate positions in the original ordered batch can both execute. Use a trusted review reference to distinguish resource versions. See recovery below.
- `Agent.context(step)` supplies fresh messages on each request. `Agent.project(item, output)` may return text or an awaitable and controls what the model sees. `ContextWindow(chars=..., tool_chars=...)` bounds the view and invalidates affected reads. Its optional synchronous summary sees evicted text without media or provider state. Critical input that cannot fit returns `context_limit`. Set `agent.session(history_chars=n)` to retain a suffix of whole committed turns including media references. An oversized turn is dropped as a unit. Fixed instructions and unfinished exchanges are exempt. The default keeps all committed turns. This limit does not bound in-flight results or opaque provider objects. Project large results to short summaries or authorized references before replay. Edit history only when idle. A manually seeded session can detach its list for indexing or privacy. Read back session.messages and explicitly opt in before supplying opaque state. During a run use steering. Use `session.clear()` to invalidate live work and clear pending state. An uncertain operation must be reconciled first. Revoke durable grants and invalidate any stored checkpoints separately.

## Run controls

- Budget limits rounds, total seconds, per-request model_seconds, tool calls, per-batch size, cumulative tokens and single-request max_output_tokens. The last round reserves space for a final answer. Optional `estimate_input(request)` reduces the output allowance. Without a reliable estimate input cost is unknown until billed. Missing usage stops token-limited runs. `result.cost(input_rate, output_rate)` uses split reported counters and returns None if incomplete.
- Share one `SharedBudget(Budget(...))` across runs of a task. Token-capped requests take turns to avoid spending the same remainder. Only delegate from tools or between requests, outside the metered model call. Each child starts with an empty session and no tools. Pass a subset of identical parent bindings via `run.child(agent, allowed_tools=...)`. Keep the parent open until children settle. Shared elapsed time counts the union of active runs and excludes idle approval waits. To resume a waiting child, call `parent.child(member, allowed_tools=allowed, checkpoint=state)` on the same parent. For native workers, `limit, balance = current_budget.remaining(original=prior_limit, rounds=used, tool_calls=calls, seconds=elapsed, tokens=reported)` intersects limits and deducts usage. Time exhaustion raises `asyncio.TimeoutError`. A missing balance ends the task. Checkpoints tied to a live pool require that same account.
- `dry_run=True` performs one real inference and pure validation. `result.planned` preserves untrusted intent even on a rejected batch. `result.checks` separates schema validity, visibility and permission. A ready call still requires live authorization. Keep preflight pure. The run skips dispatch, tool permission callbacks, confirmation, replay and session commit.
- `on_event` receives lifecycle metadata. `run.events` retains at most 256 compact records, trimming 64 at a time. Events carry task, run, parent, zero-based step and applicable call IDs. Treat provider call IDs as untrusted. Default tracing omits text and arguments. For deltas use `async with run.stream(message) as events` and iterate with `async for event in events`. All deltas and status events share a 32-entry FIFO with backpressure. Drain the stream to observe the terminal status and the original exception. Use `run.stream(answers={...})` or `run.stream(inference_only=True)` for recovery. The producer runs once. Leaving early cancels and joins it. Check `run.result` before publishing the final answer. Stream text is provisional and private.
- Call `run.steer(text, scope=..., kind="note")` on the active standard run. Use `correct` to discard stale proposals before dispatch and `member` for untrusted peer data. The receipt transitions from pending to in_context and then processed or unconsumed. A processed input reached a successful model response, not necessarily a completed task. The owner must handle unconsumed inputs. Only the authenticated host may submit owner instructions or pause, cancel and revoke controls. Prepared plans keep their native input and confirmation transactions.

## Pausing and recovery

Each new run has a fresh `run_id`. Resuming preserves the original `task_id`, usage, elapsed time, tool decisions and write receipts. A provider call ID pairs transcript rows. A write receipt ID identifies the actual operation. Inputs do not identify tasks.

```python
from yawn_agent import ModelError

async def save(session):
    try:
        return await session.run("Save the document")
    except ModelError:
        if session.checkpoint is None or session.uncertain:
            raise
        return await session.resume(inference_only=True)
```

- `resume()` continues with live tools and rechecks access to settled writes before sending history. `resume(inference_only=True)` disables all tools for this attempt and requires no pending external handoff. It can still fail or run out of budget. Use a fresh `session.run(input)` after completion to intentionally repeat. `session.discard()` abandons a known pending task without clearing previous turns.
- `result.reason == "stop"` commits the final answer. `waiting` and `paused` keep checkpoints. `stopped` ends tool dispatch without committing a final assistant message. `budget`, `usage_missing` and `context_limit` stop further work. `cancelled` and `revoked` are control outcomes. External cancellation, timeouts and model exceptions propagate. Only verified operations are reusable. Failed output projection still leaves a success receipt. A failed final request counts as a round. Unknown usage blocks any token-capped continuation.
- `unknown` or cancellation during a write requires verification even if the caller never received a result. Read `op = session.uncertain`. Check the destination and call `session.reconcile(op.id, outcome="success")` or use `"not_executed"` if the destination proves nothing happened. A revoked `reconciliation_only` checkpoint can only be reconciled and discarded. A still-authorized task can resume. `"unknown"` keeps the block. Call ID reconciliation has been removed. Use `discard()` after reconciliation to abandon a verified task. A tool must return `status="failed"` only for a definite failure. Interrupted and cancelled write results are uncertain.
- Use the same scope for the full conversation. Live authorization and review references must cover both dispatch and access to prior receipts. A revoked conversation with committed history requires `clear()` before reuse. Clearing also invalidates outstanding run objects. Do not use clearing to bypass verification.

A synchronous `review(invocation)` returns None, or `Wait("confirm", prompt, reference)` for an approval, `Wait("ask", ...)` for an answer, or `Wait("external", ...)` for a result supplied by the host. The reference must bind the identity, target, authorization and resource revision. Use a distinct trusted scope per actor. The host authenticates each answer. Resume with a fresh run on the same session and `await run.resume({request.id: True})`. False declines, strings supply answers or external results. Partial answers are supported. Rebind the live checks on every resume. A changed review or binding invalidates the old confirmation.

The session keeps one checkpoint with the pending suffix, settled history, correlation IDs, consumed limits and no provider continuations. A pause during recovery preserves outstanding operations and submitted answers. Fresh proposals superseded before admission may be dropped. By default tool versions are unique per registration. For cross-process recovery assign a stable `version` and change it whenever a binding changes. Use `snapshot.dumps(accept)` only after the host has reviewed the entire snapshot for private data, including tool arguments and attachment references. Load trusted data with `Checkpoint.load(source, claim)`. The store must atomically claim the current snapshot ID once in its original scope and reject stale, cleared or revoked data. Persist a new snapshot when paused again. Consume or invalidate the in-memory original when transferring ownership. The host must reject old exported copies after a claim, replacement, erasure or revocation. Sensitive credentials, raw outputs, callables and client objects do not belong in messages or arguments. The library cannot atomically commit external writes and the host store.

## Prepared prompts and workers

For a host that already assembles a multimodal prompt, pass a `RunPlan` to `AgentRun` and call `await run.run()`. The plan owns its transcript and must be scoped to one conversation. Use its `complete(step)` to make one model request. Pass `step.current` to transports that can queue or retry a request so they can recheck access immediately before dispatch. This callback expires when complete returns, even if the session stays active. For tools, bind a synchronous `preflight(invocation)`, an async `execute(invocation)` that returns `ToolOutput`, and `replay(reply, outputs)`. Replay can synchronously return None or asynchronously finish settlement and return None or a new absolute round ceiling. The optional inference adapter provides `replay_batch` for native chat messages. No partial exchange is appended on revocation. External side effects and host-owned context are the host's responsibility.

- Return normalized arguments as a dict from preflight to dispatch with item.raw_arguments preserved, True for unchanged arguments, False to reject the whole batch, or a ToolOutput to skip only this call and supply its denial text. Set `repair` to describe malformed JSON to the model, or omit it to stop on invalid calls. The runtime validates IDs and JSON before running any handler. The host performs post-processing inside replay. An approved extension can raise the run round limit. Shared ceilings still apply. Use `ToolOutput(stop=True, content=...)` to stop at the current call. Only `final_tools` can execute on a prepared plan's last round. If `stop_tools` closes dispatch during a serial batch, the run replays only the completed prefix, drops any continuation for the full batch and requests a text-only final turn.
- If access to a later tool is denied, the plan receives only the completed prefix. Revoking the whole session suppresses replay. To allow progress reports or explicit delivery after the normal call limit, bind `control_tools` and `repair`. Every position still counts. Subsequent ordinary calls receive the `budget` repair output. Final-round restrictions apply independently.
- Pass `ReadCache` only for repeatable reads. Returning no key invalidates previous reads. Set `cacheable=False` on failed reads. `on_event` observes metadata without controlling the run.
- `anchored_window` returns a text window and its next anchor. Store the anchor per authorization scope. `compact_tools` replaces older result rows in the working list without modifying shared history rows. Pass `on_compact=step.forget_reads` to allow a fresh read only when the original result was shortened.
- `ready_tasks` validates a dependency graph and selects runnable workers. `run_team` accepts host callbacks for atomic claims, isolated work, result settlement and authorization. It cancels and drains siblings on exit. Share a `WorkerPool(limits)` across queues and use `async with pool.slot(key)` around each job. The callback returns the global and per-key limits. New admissions respect changed limits without losing active reservations. The host supplies keys, quotas and persistence.

## Parameter validation

Executable tools accept a JSON Schema subset. Use object properties, required fields, boolean additionalProperties, arrays with items and length bounds, strings with length bounds, booleans, nulls, integers, numbers with inclusive bounds and scalar enums. Unsupported constraints fail at registration. Use `additionalProperties: false` to close an object. Parameters are snapshotted at definition and checked for the entire batch before the first handler. Business rules and resource access remain the responsibility of the handler. Use `RunPlan` for prepared transcripts. Version 0.4 removes the lower-level AgentEngine entry point so every run applies the same validation, session and authorization rules.

For prepared tools, `normalize_arguments(name, properties, required, args, convert=...)` applies the same nested constraints with a scalar callback `convert(value, schema, field)`. The callback owns any additional scalar rules. Declared objects default to closed, explicit null omits a declared property and `additionalProperties=True` retains extra fields. Translate `ArgumentError.field`, `rule` and `expected` into correction hints at the application boundary. Strict executable tools never coerce input.

For an idempotent write, keep one `WriteLedger` per turn. Compute `key = call_key(name, normalized_arguments)` after authorization. `claim(key)` returns a detached previous result or reserves the operation and returns None. An active claim raises `WriteInProgress`. Only the claimant may `record(key, outcome)` and must `release(key)` in a finally block. Store uncertain outcomes when repeating the action would be unsafe. This is in-memory coordination within one event loop.

## Structured tools and approvals

Use ordinary sessions for conversations. Reuse the definition across independent owners, creating a fresh SharedBudget for each logical job. Once the job and its children are complete, drop the account. Reusing it across new jobs carries the old consumption forward. AgentRun owns one execution. A RunPlan owns native prompt assembly, replay and host policies. Both paths use AgentRun._run.

```python
from dataclasses import dataclass
from yawn_agent import Agent, Structured, Wait, tool

@dataclass
class Summary:
    lines: list[int]
    conclusion: str | None = None

async def investigate(model, allowed_lines):
    report = Structured(Summary, validate=lambda r: set(r.lines) <= allowed_lines)
    result = await Agent(model, output=report).session().run("Cite relevant lines")
    if result.reason == "stop":
        return result.value

async def approve(model, save, scope, target_revision, ask):
    def confirm(item):
        return Wait("confirm", f"Save {item.arguments['name']}?", target_revision())
    session = Agent(model, [tool(save, confirm=confirm)]).session(scope=scope)
    result = await session.run("Save notes")
    while result.waiting:
        pending = result.waiting[0]
        result = await session.resume({pending.id: await ask(pending.wait.prompt)})
    return result
```

- The example assumes trusted host functions, a resource-bound revision and an authenticated decision. `confirm` marks a write. Choose either a per-tool confirmation or a session review. `tool` also accepts nested dataclasses, homogeneous enums, annotated fields and optionals. Defaults apply only to absent fields. Recursive shapes and ambiguous unions fail during registration. Unsupported factories require an explicit argument. Keep dataclass constructors pure. A constructor that changes approved fields prevents the handler from running. `Structured` uses a system instruction plus local validation. A bad draft gets at most one repair by default, subject to remaining limits. Tools stay closed for repairs. Deliver only after a successful final result, never a streaming preview.
- `run.discover(query="archive", limit=5)` searches visible metadata. `run.activate(names=("archive",))` adds an exact optional selection to ungrouped tools. Rebind the same selection, groups, authority and scope on recovery. Refresh permissions before using discovery metadata. For blocking functions choose `tool(fn, thread_limit=2)` on one event loop. Cancellation waits for the worker thread to finish and keeps its slot until then. Bound external I/O in the handler. For queued tools recheck `await ctx.current()` with the injected ToolContext just before sending. Validate the resource at the destination as well. A timed-out write still needs verification.
- `await ctx.progress(done, total, "read")` sends up to 32 numeric observations per invocation. Use non-sensitive stage codes. The steering queue accepts up to 32 data entries of 16,384 characters each, with pause, cancel and revoke reserved. After the platform confirms delivery, `await run.mark_delivered(result)` acknowledges processed receipts for that run. Across process exits, the host needs its own delivery ledger.
- `result.rounds` counts entry into model or prepared plan calls. `attempts` requires explicit transport evidence and defaults to unknown after an unmetered call. `calls` retains the batch position accounting. `proposals`, `dispatched` and `reused` separately record proposals, executor entries and cache or receipt hits. Events report phase wall times in seconds when observed. Provider queue delays inside a host callback are included in that call. Missing billing fields remain unknown.
- For large results bind `Agent(..., project=store.project).session(scope=store.scope, current=store.current)` with [Results](src/yawn_agent/results.py). Give each result set a private directory, owner, revision, absolute expiry and live permission check. A single writer maintains the sparse index. Keep the source under host control. Invalidate on changes, erase with `store.clear()` and revoke any snapshots. The default retains full results. The [20 MiB example](examples/investigate.py) includes bounded pages, real line verification and reviewed exports.

For prepared plans, `run.settled_tools` contains the names of actual successful dispatches after replay succeeds. The next complete callback receives that evidence as `step.settled_tools`. It excludes denials and cache hits. Check parameters, continuing permission and delivery in the host transaction. Use `cancel_and_join(tasks, pending=already_stopping)` to drain tasks whose cleanup has already begun.

## Upgrade and recovery contract

From rc2, use named arguments other than the first text argument when constructing AgentResult. Read `exhausted` from the result. It follows `reason == "budget"`. Replace call-ID reconciliation with operation IDs and check the new in-flight Team.tell behavior above.

Use 0.7.0rc7 with adapter 0.7.0rc4 and inference 0.1.15 for metered retries. See the [execution lifecycle](docs/architecture/lifecycle.md). [Local stdio](integrations/yawn-agent-mcp/README.md) is a separate opt-in. The core has no third-party runtime dependencies. Finish or reconcile old tasks in their original environment first. Checkpoint format 3 requires the new loader. Session and shared account snapshots remain at format 1. It refuses legacy or unknown versions before claiming. No reverse conversion is supported. Stop consumers before rollback and restore the original wheels and their own compatible state together.

Bind `persist=job.save` to the session for durable writes. This synchronous transaction must check the current owner and cursor, atomically replace the record and return None, raising on failure. It saves the approved intent before dispatch, then updates each outcome. After a crash a pre-dispatch record is uncertain until verified by the target. Persist the reconciled state before proceeding. Use explicit tool versions across processes, rotating the version on any implementation, authority or binding change. Never transfer a live parent or allow two owners to spend the same shared account. After verification, inference-only recovery may also discard a pending local suffix. Resolve external handoffs separately. A host must seal success, manage expiry and revocation, and record delivery independently. See [organize](examples/organize.py) for SQLite claims and independent target evidence.

Run `python -I examples/evaluate.py` from a checkout with the package installed. Use `--case B`, `--output new.json`, or `--failed previous.json`. [Replay](examples/replay.py) compares synthetic permits, denials and missing tools with no real effects. [Team review](examples/team_review.py) handles partial evidence and two bounded revisions.

## Local build

Python 3.10 or newer is required. Build with `uv build`, install the wheel in a clean virtual environment, and run `python -I examples/calculator.py`. Tests use the standard library and offline fixtures.

## License

Apache-2.0, carried forward from the source project. See LICENSE and ORIGIN.md.

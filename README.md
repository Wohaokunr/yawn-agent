# yawn-agent

Asynchronous agent runs, tool orchestration and model ports.

Implement `async complete(request: ModelRequest) -> Reply` and reuse one `Agent` across independent sessions. For a text-only interaction use `await AgentRun(agent, session).run("Hello")`. Create a fresh run for each message. A session accepts only one active run and commits history only after a successful final answer. Use a separate session per identity and visibility scope. Tool results remain in history. Provider continuations are discarded on commit by default. Only use `AgentSession(retain_continuations=True)` for a trusted, isolated in-memory conversation that needs opaque state across turns. Never serialize those messages or reuse that session across identities.

A typed `Tool(..., parallel_safe=True)` promises independent, read-only execution. A validated batch runs concurrently only when all tools opt in and no per-call authorization, revocation callback or read cache is attached. Results retain request order. Side effects, prepared plans and mixed batches remain serial.

## Run controls

- `allowed_tools` restricts both discovery and execution. An empty set disables all tools. Pass `current` for revocable session access and `permit` for a final per-call decision. Both are async callbacks and must return True. Models receive the same check in `ModelRequest.current`. Recheck it before each queued request or retry and raise `ModelError("revoked")` on denial. The run returns a revoked result without committing pending history. The host owns business permissions, persistent state, confirmation and idempotency.
- `Budget` limits rounds, seconds, total tokens, calls per batch and calls per run. The last round is reserved for text. Models receive the remaining token limit. Unknown usage stops a token-limited run. The budget checks reported usage after each response and cannot prevent upstream charges.
- `AgentResult` reports text, reason, rounds and tokens. A missing token count stays unknown. Empty answers, invalid calls, revocation and exhausted budgets do not commit a turn. Explicit permission denial returns `stopped`. Timeouts and cancellation propagate and release the session. Earlier tool effects cannot be rolled back by the library.
- Use `AgentRun(..., dry_run=True)` for one model request with the live access checks and budgets. It returns `preview` for text or `planned` with the proposed calls in `result.planned`. Arguments are untrusted proposals. The run skips dispatch, tool permission callbacks, replay, streaming publication, regeneration and history commit. The model request still consumes resources.
- Pass an async `on_text` callback for provisional text from streaming models. Model implementations may await `request.on_text(chunk)` when present. Verify the final result before sending or persisting output. The event list stores model steps, tool names and call identifiers without messages or arguments.

## Prepared prompts and workers

For a host that already assembles a multimodal prompt, pass a `RunPlan` to `AgentRun` and call `await run.run()`. The plan owns its transcript and must be scoped to one conversation. Use its `complete(step)` to make one model request. Pass `step.current` to transports that can queue or retry a request so they can recheck access immediately before dispatch. For tools, bind a synchronous `preflight(invocation)`, an async `execute(invocation)` that returns `ToolOutput`, and a synchronous `replay(reply, outputs)`. The optional inference adapter provides `replay_batch` for native chat messages. No partial exchange is appended on revocation. External side effects and host-owned context are the host's responsibility.

- Return True from preflight to dispatch, False to reject the whole batch, or a ToolOutput to skip only this call and supply its denial text. Set `repair` to describe malformed JSON to the model, or omit it to stop on invalid calls. The runtime validates IDs and JSON before running any handler. `after_batch` runs once after successful replay. Use `ToolOutput(stop=True, content=...)` to stop at the current call. Only `final_tools` can execute on a prepared plan's last round. If `stop_tools` closes dispatch during a serial batch, the run replays only the completed prefix, drops any continuation for the full batch and requests a text-only final turn.
- If access to a later tool is denied, the plan receives only the completed prefix. Revoking the whole session suppresses replay. To allow progress reports or explicit delivery after the normal call limit, bind `control_tools` and `repair`. Every position still counts. Subsequent ordinary calls receive the `budget` repair output. Final-round restrictions apply independently.
- Pass `ReadCache` only for repeatable reads. Returning no key invalidates previous reads. Set `cacheable=False` on failed reads. `on_event` observes metadata without controlling the run.
- `anchored_window` returns a text window and its next anchor. Store the anchor per authorization scope. `compact_tools` replaces older result rows in the working list without modifying shared history rows. Pass `on_compact=run.forget_reads` to allow a fresh read only when the original result was shortened.
- `ready_tasks` validates a dependency graph and selects runnable workers. `run_team` accepts host callbacks for atomic claims, isolated work, result settlement and authorization. It cancels and drains siblings on exit. Share a `WorkerPool(limits)` across queues and use `async with pool.slot(key)` around each job. The callback returns the global and per-key limits. New admissions respect changed limits without losing active reservations. The host supplies keys, quotas and persistence.

## Parameter validation

Executable tools accept a JSON Schema subset. Use object properties, required fields, boolean additionalProperties, arrays with items and length bounds, strings with length bounds, booleans, nulls, integers, numbers with inclusive bounds and scalar enums. Unsupported constraints fail at registration. Use `additionalProperties: false` to close an object. Parameters are snapshotted at definition and checked for the entire batch before the first handler. Business rules and resource access remain the responsibility of the handler. Use `RunPlan` for prepared transcripts. Version 0.4 removes the lower-level AgentEngine entry point so every run applies the same validation, session and authorization rules.

For prepared tools, `normalize_arguments(name, properties, required, args, convert=...)` applies the same nested constraints with a scalar callback `convert(value, schema, field)`. The callback owns any additional scalar rules. Declared objects default to closed, explicit null omits a declared property and `additionalProperties=True` retains extra fields. Translate `ArgumentError.field`, `rule` and `expected` into correction hints at the application boundary. Strict executable tools never coerce input.

For an idempotent write, keep one `WriteLedger` per turn. Compute `key = call_key(name, normalized_arguments)` after authorization. `claim(key)` returns a detached previous result or reserves the operation and returns None. An active claim raises `WriteInProgress`. Only the claimant may `record(key, outcome)` and must `release(key)` in a finally block. Store uncertain outcomes when repeating the action would be unsafe. This is in-memory coordination within one event loop.

## Local build

Python 3.10 or newer is required. This is an unpublished candidate. Build with `uv build`, install the wheel in a clean virtual environment, and run `python -I examples/calculator.py`. Tests use the standard library and offline fixtures.

## Example

```python
"""No credentials or network required."""

import asyncio

from yawn_agent import (
    Agent,
    AgentRun,
    AgentSession,
    Message,
    ModelRequest,
    Reply,
    Tool,
    ToolCall,
    ToolSpec,
)


class CalculatorModel:
    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        if last.role == "user":
            assert request.tools[0].name == "add"
            return Reply(
                tool_calls=(ToolCall("calc_A", "add", '{"a":14,"b":28}'),),
                finish="tool_calls",
            )
        assert last.role == "tool" and last.call_id == "calc_A"
        return Reply(last.text)


async def add(args: dict[str, object]) -> str:
    a, b = args["a"], args["b"]
    if not isinstance(a, int) or not isinstance(b, int):
        raise ValueError("Expected two integers")
    return str(a + b)


async def main() -> None:
    spec = ToolSpec(
        "add",
        "Add integers",
        {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    )
    definition = Agent(CalculatorModel(), (Tool(spec, add),))
    session = AgentSession()
    run = AgentRun(definition, session)
    result = await run.run(Message("user", "14 + 28"))
    assert result.text == "42"
    assert [e.kind for e in run.events] == ["model", "tool", "model"]
    print(result.text)


if __name__ == "__main__":
    asyncio.run(main())
```

## License

Apache-2.0, carried forward from the source project. See LICENSE and ORIGIN.md.

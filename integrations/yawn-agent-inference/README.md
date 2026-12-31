# yawn-agent-inference

**[预发布版 0.7.0rc4](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7)** · 核心 0.7.0rc7 · [推理库 0.1.15](https://github.com/Wohaokunr/yawn-inference/releases/tag/v0.1.15)

`usage_fields(usage: dict[str, int], *, attempts: int | None = None) -> UsageFields` 将传输记录映射成 `attempts`、`tokens`、`reported_tokens`、`input_tokens`、`output_tokens`。标准端口和原生宿主调用相同的函数。只有明确零次且无计量记录时才将缺失消耗映射为零。业务计费仍由宿主完成。

InferenceModel translates the public agent model port to the public inference client. The adapter supports text, links to images, audio, file references, tool calls and an optional streaming mode. Unsupported fields produce errors. Missing usage remains unknown. Routes only receive declared input modalities. Provider credentials belong in Client, never in an agent prompt.

The model forwards each run's access check to the transport. It stays local even when multiple agents share a single client. Revocation prevents a queued retry from sending the prompt again.

`ModelRequest.max_output_tokens` limits one response. The adapter uses the lower of that limit and the remaining task allowance, including for callers that set only `remaining_tokens`. Without a reliable input estimate the request can still exceed a task budget. `Reply.tokens`, `input_tokens` and `output_tokens` report available counts independently. Missing counts remain `None`.

Version 0.7.0rc4 requires `yawn-agent>=0.7.0rc6,<0.8` and `yawn-inference>=0.1.15,<0.2`. The adapter reports explicit transport attempts separately from reasoning rounds, including protocol fallback and retries. On a classified failure, `ModelError` exposes the same three counters. The agent charges them before saving recovery state. If a write succeeded and only the final answer is missing, use `await session.resume(inference_only=True)` after verifying the task can continue. A missing total with a task token cap stops recovery with `usage_missing`. Keep the client's cumulative counters separate from task totals.

A local rejection before the first attempt consumes one agent round and zero model tokens. Once an attempt starts, missing counters remain unknown. Both Client and borrowed Endpoint timeouts are reported as `ModelError("timeout")` with attempt and available token counts. This includes timeouts raised while collecting a borrowed stream. Use a fresh Endpoint per request. The adapter relies on the transport invoking `Request.on_attempt` before sending.

When only some attempts reported a total, `Reply.tokens` or `ModelError.tokens` remains `None`. The adapter forwards their known subtotal in `reported_tokens`. A missing total still prevents further inference under a token cap. The agent adds the exact count when available, otherwise the lower bound, to the task's cumulative `AgentResult.reported_tokens`.

One protocol exception applies without a token cap. If the endpoint retries an unsupported `tool_choice`, both sends count toward `attempts`, while usage comes from the accepted response. Any separate charge for the protocol rejection requires verification with the provider. A token cap disables this fallback.

`provider_reply` accepts an agent `Reply`, an inference `Completion` or an external provider message. Only external messages need decoding. If an external message has invalid tool calls, the returned failure still carries the reported token count. Incomplete results discard tool calls and private replay state.

## OpenAI-compatible connections

```python
from yawn_agent_inference import openai_model
from yawn_agent import Team


async def review(model_name, api_key, members, lead, goal):
    async with openai_model(model_name, api_key=api_key) as model:
        return await Team(model=model, members=members, leader=lead).run(goal)
```

`openai_model(model, *, api_key, base_url="https://api.openai.com/v1", api="chat")` yields an `InferenceModel`. Pass `api="responses"` for the Responses protocol. The context owns the client and closes it on exit, including exceptional exits. Await all users inside the block. Applications with an existing client can still pass `InferenceModel(client)` and keep ownership. The helper does not read credentials from the environment.

## Streaming

Supplying an async `on_text` callback to `AgentRun` requests streaming automatically. The callback receives provisional text only. A malformed stream, cancellation or refusal can still invalidate the final answer. YawnInference collects and closes the stream. Tools run only after the stream finishes. Native tool continuations are automatic and scoped by YawnInference. For a custom Chat endpoint explicitly requiring unbound reasoning text, `include_reasoning=True` remains opt-in. For multiple related runs, a private in-memory `SessionState(retain_continuations=True)` passed to `AgentRun` also preserves final text turns on rc9. With the published rc7 core this state was created with `AgentSession(retain_continuations=True)`. Keep the default for durable or shared history.

## Local build

Python 3.10 or newer is required. Install the matching yawn-agent and yawn-inference wheels first. Build with `uv build`, install the wheel in a clean virtual environment, and run `python -I examples/calculator.py`. Tests use the standard library and offline fixtures.

## Example

```python
"""Exercise the entire adapter loop using an offline transport."""

import asyncio

from yawn_agent import Agent, tool
from yawn_inference import Client, Completion, Invocation, Request, Route

from yawn_agent_inference import InferenceModel


class Offline:
    async def complete(
        self, route: Route, request: Request, timeout: float
    ) -> Completion:
        last = request.messages[-1]
        if last["role"] == "user":
            assert request.tools[0]["function"]["name"] == "add"
            return Completion(
                calls=(Invocation("x", "add", '{"a":3,"b":8}'),), finish="tool_calls"
            )
        assert last["tool_call_id"] == "x"
        return Completion(last["content"])


@tool
def add(a: int, b: int) -> str:
    """Add two integers."""
    return str(a + b)


async def main():
    route = Route("example", "https://example.invalid", "offline")
    async with Client({"default": route}, transport=Offline()) as client:
        session = Agent(InferenceModel(client), tools=[add]).session()
        answer = await session.run("3+8")
        assert answer.text == "11"
        print(answer.text)


if __name__ == "__main__":
    asyncio.run(main())
```

## License

Apache-2.0, carried forward from the source project. See LICENSE and ORIGIN.md.

## Prepared prompts

Use `await InferenceModel(endpoint, route=task).complete(request)` with a native
`yawn_inference.Request` when the application already builds a chat transcript.
The adapter skips message translation and maps the normalized result to one
`Reply`. Bind a fresh `Endpoint` per exchange and pass the current round's
access check into `Request.current`. For a prepared request pass
`token_budget=step.remaining_tokens` and `max_tokens=step.max_output_tokens`.
Supply `input_reserve` when the host knows the input estimate. Typed requests
forward all three. A capped Client stops retries on missing usage or when the
same input cannot fit again. The adapter maps these limits to metered
`usage_missing` and `budget` replies.

`replay_batch(messages, reply, outputs)` appends an assistant turn and one text
output per call in the original order. Incomplete batches, missing or duplicate
call IDs and mismatched outputs raise `ModelError` before the transcript changes.
Keep provider continuations in the live transcript only.

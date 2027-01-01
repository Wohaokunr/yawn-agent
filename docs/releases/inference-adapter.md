# 独立适配包历史变更

本页归档 `yawn-agent-inference` 的发布记录。当前入口和迁移步骤见[新版指南](migration-rc10.md)。

## [0.7.0rc4](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc7) · 预发布版

公开 `usage_fields` 和 `UsageFields`，普通回复、异常和原生宿主共用计量映射。明确未发出的零次尝试与已发送但缺报分开处理。新增 `openai_model` 异步上下文入口。配套核心 0.7.0rc7、推理库 0.1.15。

## 0.7.0rc3

Preserve shared token balances on local validation and route rejection. Report borrowed endpoint timeouts with attempt counts and known usage. Carry reported retry subtotals on replies and errors even when the total is unknown. Requires yawn-agent>=0.7.0rc5,<0.8 and yawn-inference>=0.1.14,<0.2.

## 0.7.0rc2 — local candidate

Forward total token allowance and estimated input separately from the output ceiling. Return metered budget and usage_missing outcomes to the agent. Requires yawn-agent>=0.7.0rc4,<0.8 and yawn-inference>=0.1.13,<0.2.

## 0.7.0rc1 — local candidate

Report transport attempts on replies and classified errors. Preserve the caller's attempt observer. Requires yawn-agent>=0.7.0rc1,<0.8 and yawn-inference>=0.1.11,<0.2.

## 0.6.0 — local candidate

Map the request's reported usage to `ModelError` on classified failure, including failed retries and rejected streams. A resumed task keeps that charge. Requires `yawn-agent>=0.6.0,<0.7` and `yawn-inference>=0.1.10,<0.2`.

## 0.5.0 — local candidate

Forward the run's per-request output limit and expose reported input, output and total token counts separately. Use YawnInference's single completion contract for partial responses, refusals and replay state. Requires yawn-agent 0.5.0 and yawn-inference 0.1.9 or newer in their respective minor series.

## 0.4.4 — local candidate

Map normalized completions directly. Retain usage on malformed provider replies and discard incomplete replay state. Reject ambiguous call IDs and non-text outputs before appending a batch. Requires yawn-agent 0.4.5 and yawn-inference 0.1.8 or newer in the same minor series.

## 0.4.3 — local candidate

Delegate stream collection, cleanup and assistant message encoding to yawn-inference. Preserve typed requests, prepared prompts and private replay state.

## 0.4.2 — local candidate

Forward ModelRequest.current to the inference transport so delayed retries obey the original grant.

## 0.4.1 — local candidate

Pass private continuation objects through tool and text turns. The protocol package decides which fields can be sent.

## 0.4.0 — local candidate

InferenceModel accepts prepared Request values on a Client or a borrowed Endpoint. Both paths preserve finish status, tool correlation, usage and private continuations.

## 0.3.0 — local candidate

Replay correlated tool exchanges into host-provided chat histories. Forward known usage when decoding host model replies.

## 0.2.0 — local candidate

Support incremental text callbacks and immediate stream cleanup. Require explicit opt-in for replaying reasoning text.

## 0.1.0 — local candidate

Initial extraction. Model adapter from yawn-agent to yawn-inference.

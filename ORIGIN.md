# Source provenance

Extracted from the Apache-2.0 YawnBot working tree. The original repository retains its history. Only the reviewed package sources and offline fixtures are exported. No credentials, user data, VCS metadata, or provider recordings are included.

Baseline commit: f17ce6c62fb92422c56cf59853dd5085272003e9.

Source mapping: runtime/engine.py, private/tool_calls.py, tools/args.py and their group, private and worker call sites under src/plugins/yawn_agent.

The optional yawn_agent.integrations.inference bridge was originally distributed as yawn-agent-inference. Its mappings come from the same Apache-2.0 extraction and the original dialogue and private tool call boundaries. The pre-merge history is preserved in [the adapter changelog](docs/releases/inference-adapter.md).

Modified during extraction. Configuration, private records and business prompts remain in the host. Local application checkpoint: a0de5985.

# 把连接的生命周期放在任务上

## 从旧调用链定位问题

核对时两个默认分支均为 `main`。对照基线为 [YawnAgent 1b81da3](https://github.com/Wohaokunr/yawn-agent/tree/1b81da3575a962847feb5418b59b227fb4982797) 和 [YawnInference ab87ade](https://github.com/Wohaokunr/yawn-inference/tree/ab87ade3847073c6f93122dfbcfff3e9136165a2)。下列判断来自源码和本地复现。对照资料只用于选择方案。

- 旧 `AgentRun._infer` 直接调用 `agent.model.complete`。传入 Route 能构造，但执行时报缺少 `complete`。单独安装第三个包和手动建 Client 成了使用官方模型的前置步骤。现在只有[集成模块](../../src/yawn_agent/integrations/__init__.py)解析模型，实际发送仍由推理库完成。
- 低层 `AgentRun` 已具备逐片段回调。旧 `Agent.run` 与 `AgentSession.turn` 未接收该参数。现在公开签名把回调交给现有执行链，测试同时检查回调抛错、取消和最终结果。
- 旧 `Simulation.run` 即使没有调用者读取结果，也会复制所有历史。连续推进 n 次会复制 1 到 n 帧各一遍。新实现保留每步私有观察、结算副本和完整记录，只在 `snapshot` 时深复制全量历史。
- 同一未标记版本的工具重新注册时具有不同身份，旧错误只提示绑定变化。现在保存时指明受影响的工具，恢复前校验具名绑定。明确声明版本的工具保留原摘要算法。
- 旧 Responses 路径会静默丢掉部分扩展选项。现在保留兼容扩展，对不支持的选项发出不含请求内容的诊断。输出余额计算原本就能正确得到 `min(80, 100 - 30) = 70`，继续沿用这一规则。

## 参考实现与取舍

| 对照资料 | 从实现确认的机制 | 用在 Yawn 的地方 |
| --- | --- | --- |
| [Pydantic AI 模型配置](https://ai.pydantic.dev/models/overview/) · [infer_model](https://github.com/pydantic/pydantic-ai/blob/main/pydantic_ai_slim/pydantic_ai/models/__init__.py) | 在明确的解析位置区分配置和已有模型 | 保留自定义 Model，官方配置用具名 Route，避免再增加字符串解析和全局注册表 |
| [OpenAI Agents 模型](https://openai.github.io/openai-agents-python/models/) · [OpenAIProvider](https://github.com/openai/openai-agents-python/blob/main/src/agents/models/openai_provider.py) | `get_model` 使用 `_get_client`，已有客户端可以注入 | Route 延迟到首次获准调用再绑定，外部客户端归宿主。跨独立 `asyncio.run` 不继承上一轮事件循环的网络对象 |
| [Vercel AI SDK 的循环控制](https://ai-sdk.dev/docs/agents/loop-control) · [ToolLoopAgent](https://github.com/vercel/ai/blob/main/packages/ai/src/agent/tool-loop-agent.ts) | 逐步准备工具和输入，停止条件独立于工具定义 | 复用现有选择器、预算与末轮收尾，在每次发送和派发前核权。保留完整工具目录供发现，不自动引入选择模型 |
| [LangGraph 的中断](https://docs.langchain.com/oss/python/langgraph/interrupts) · [持久执行](https://docs.langchain.com/oss/python/langgraph/durable-execution) · [异步循环](https://github.com/langchain-ai/langgraph/blob/main/libs/langgraph/langgraph/pregel/_loop.py) | 恢复可能再次执行先前代码，副作用需可核验。异步循环有明确退出边界 | 暂停时关闭自建资源，恢复只消费已领取的状态。工具授权、写前登记、回执与对账仍然独立 |
| [smolagents 文档](https://huggingface.co/docs/smolagents/en/reference/agents) · [_run_stream](https://github.com/huggingface/smolagents/blob/main/src/smolagents/agents.py) | 按步骤推进任务并发布过程信息 | 文字预览、事件流和最终结果复用 `AgentRun`。工具只在完整回复通过校验后执行 |
| [HTTPX 异步客户端](https://www.python-httpx.org/async/) · [客户端源码](https://github.com/encode/httpx/blob/master/httpx/_client.py) | 复用有作用域的异步客户端，显式关闭传输和流 | 将池移出工具循环和居民决策，保留每次交换独立的 Endpoint。由任务或长期服务管理池 |
| [AnyIO 取消](https://anyio.readthedocs.io/en/stable/cancellation.html) · [asyncio 后端](https://github.com/agronholm/anyio/blob/master/src/anyio/_backends/_asyncio.py) | 取消过程中，等待清理也可能再次被打断 | 推理库已有 `_finish_close` 保护关闭，Agent 先取消并等待生产者和子执行，再关闭 Client。只有推理包依赖 AnyIO |

协议以实际安装的 [OpenAI Python SDK](https://github.com/openai/openai-python) 3.77.0 为验收对象。核对了本地异步客户端、`with_options`、重试、Responses 输入类型与请求编码。SDK 本身有重试机制，库管理的出站连接显式关闭 SDK 自动重试，保留每次发送前的权限和预算检查。该版 SDK 的实际 HTTP 实现为 `httpx2`，HTTPX 文档用于核对连接所有权设计。[HTTP 级测试](../../tests/inference/test_responses.py)使用实际 SDK 和本地传输，不据此推断线上模型能力。

## 为什么果树有两种任务

[ReAct](https://arxiv.org/abs/2210.03629) 讨论观察和行动的交替。库存未知时，让模型先提出查询，依据结果再决定采摘。库存已经完整提供时，单次意图即可，资源冲突留给世界结算。[ToolSandbox](https://arxiv.org/abs/2408.04682) 和 [τ-bench](https://arxiv.org/abs/2406.12045) 强调有状态工具任务和目标状态的评价。因此验收核对真实库存和饥饿值，另测口头宣称成功、重复采摘及两人争抢。三次请求和一次请求对应固定响应脚本，两种输入的信息量不同，不能推算真实模型的节费比例。

[Lost in the Middle](https://arxiv.org/abs/2307.03172) 关于长输入位置的研究提示，应按任务管理有效输入。这里保留 `ContextWindow`、`history_chars` 和检查点的不同语义。只裁剪获准的视图，不能为压缩输入破坏未完成工具交换。[多智能体失败研究](https://arxiv.org/abs/2503.13657) 提醒检查协作关系和结果验证。团队测试核对成员身份、委派范围与候选接纳，模拟则交给统一结算。

[工厂模式可用性研究](https://www.cs.cmu.edu/~NatProg/papers/Ellis2007FactoryUsability.pdf) 比较了构造器与工厂的使用难度。首个示例直接从 `Agent(model=route)` 开始。保留宿主注入接口，移除重复的 `openai_model` 工厂。以上是工程取舍，未对本库做用户学习时间实验。

[实际执行顺序](../architecture/lifecycle.md) · [测量方法与结果](../performance/routes-rc10.md) · [公开接口取舍](../api/surface.md)

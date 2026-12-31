# rc4 对照研究

后续研究见 [rc5 恢复、投递与协作边界](recovery-rc5.md)。

2026-12-29 分别查询 PyPI 发布版本与官方仓库主线，按提交读取下面的实现和测试。文档和讨论解释设计动机，测试用于核实边界。没有在本机运行上游套件或拿框架间性能作比较。版本列指发布包，源码列指主线，两者可能不同。

| 正式版与文档 | 本轮读取的主线实现、断言与讨论 | 对 rc4 的决定、成本和限制 |
|---|---|---|
| [OpenAI Agents SDK 0.30.0](https://pypi.org/project/openai-agents/0.30.0/) · [文档](https://openai.github.io/openai-agents-python/sessions/) | [实现 33b7879b](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/src/agents/run_internal/session_persistence.py#L724) · [测试](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/tests/memory/test_session.py#L803) · [讨论](https://github.com/openai/openai-agents-python/pull/4181) | 会话输入与本轮新增记录分开。历史重复注入的测试仍只存六条。保留临时 context 和本轮 pending，两者来源固定，省去按内容或对象身份重建来源的代价。代价是自由重排原生输入的宿主仍须自己回填。 |
| [PydanticAI 2.85.0](https://pypi.org/project/pydantic-ai/2.85.0/) · [文档](https://pydantic.dev/docs/ai/api/pydantic-ai/usage/) | [实现 3ab4894b](https://github.com/pydantic/pydantic-ai/blob/3ab4894bcb9284157f2c81db196d73a69d3de374/pydantic_ai_slim/pydantic_ai/usage.py#L652) · [测试](https://github.com/pydantic/pydantic-ai/blob/3ab4894bcb9284157f2c81db196d73a69d3de374/tests/test_agent.py#L17590) · [讨论](https://github.com/pydantic/pydantic-ai/issues/4385) | 请求次数在发出前按已达上限判断，累计 token 有独立的超额判定。工具重试测试验证失败边界。我们让恰好用完的最后答复可以提交，所有新增工作都要有正余额。工具修正不独占一套请求账户。共享 token 额度串行计量会牺牲并行度。 |
| [AgentScope 2.0.13](https://pypi.org/project/agentscope/2.0.13/) · [文档](https://docs.agentscope.io/en/versions/2.0.13/building-blocks/agent/interrupt-agent) | [实现 818e574b](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/src/agentscope/pipeline/_team_pipeline.py#L240) · [测试](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/tests/pipeline_team_test.py#L924) · [讨论](https://github.com/agentscope-ai/agentscope/pull/4697) | 旧中断不能误伤新任务。测试重发先前的中断，新的审批仍在。采用会话代次、席位对象和运行回执核对投递对象，不要求固定负责人。宿主承担收件人、资料版本和跨进程投递去重。 |
| [LangGraph 1.3.6](https://pypi.org/project/langgraph/1.3.6/) · [文档](https://docs.langchain.com/oss/python/langgraph/persistence) | [实现 50690188](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/langgraph/pregel/_loop.py#L499) · [测试](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/tests/test_pregel.py#L936) · [讨论](https://github.com/langchain-ai/langgraph/pull/9314) | 保留部分成功写入，恢复时测试只重跑失败节点。这里只持有工具批次已回填前缀、已占用位置和未执行后缀，裁判按席位保存决定。省去图调度器及每步检查点，不能自动恢复任意 Python 协程或回滚外部动作。 |
| [AutoGen AgentChat 0.7.5](https://pypi.org/project/autogen-agentchat/0.7.5/) · [文档](https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/tutorial/state.html) | [实现 83909851](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_base_group_chat.py#L775) · [测试](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/tests/test_group_chat.py#L521) · [讨论](https://github.com/microsoft/autogen/pull/4436) | 按成员名导出团队状态，运行期间快照一致性受限。测试比较成员上下文、轮次与消息。这里在空闲或同步接受当前席位时允许快照，另核对 scope 与共享账号。宿主必须将席位、业务进度和账户放进同一事务。 |

传输层还对照了 [OpenAI Python 的重试约定](https://github.com/openai/openai-python#retries)和本地安装版本。显式次数和框架轮次不同。令受限请求的 SDK 重试关闭，统一由能够重新鉴权和观察用量的 Client 重试。自定义传输仍须遵守同一约定。

## 历史研究记录

以下保留上一轮的版本和行号，方便追溯。rc4 实现见 [rc4 架构](../releases/0.7.0rc4/architecture.md)。

## 五个 Python Agent 框架对 YawnAgent 的启发

2026-12-29 重新查询了 PyPI 正式版、GitHub 发布标签和各仓库 `main`。下文的发布源码、主线及测试链接均固定到本次读取的提交。文档链接指向官方站点，可能随上游更新。核查方式是阅读实现、测试断言及讨论，没有运行上游套件，也没有跨框架跑分。YawnAgent 的本地行号统一以 `0.7.0rc2`（`d37267b`）为准，便于用 `git show d37267b:src/yawn_agent/agent.py` 等命令复核。

**核心取舍**　把可见输入、已提交历史、执行回执和业务决定分别交给有权改变它们的一方。只维护无法从现有记录推导的状态。模型调用、工具派发、业务提交分别有成本和失败方式，相互之间不能代为确认。

## 长历史如何避免反复入库

[OpenAI Agents SDK 0.30.0](https://pypi.org/project/openai-agents/0.30.0/) 的[会话文档](https://openai.github.io/openai-agents-python/sessions/)允许回调改写模型输入。[发布版](https://github.com/openai/openai-agents-python/blob/46167fb392dda864984e2097f4157a9cef588588/src/agents/run_internal/session_persistence.py#L576-L600)和[主线](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/src/agents/run_internal/session_persistence.py#L724-L748)都让 `prepare_input_with_session` 分别返回模型输入和本轮应追加的记录。通用回调能重排、复制旧消息，SDK 要按对象身份和内容出现次数分辨来源，涉及深拷贝。[PR 4181](https://github.com/openai/openai-agents-python/pull/4181)解释了为什么同文的新消息仍应入库。[测试](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/tests/memory/test_session.py#L803-L837)让回调每轮重复首条旧消息，三轮后只保存六条。

另一个边界是裁剪。[PR 6490](https://github.com/openai/openai-agents-python/pull/6490)展示了按条数截断可能拆散模型推理和工具调用，示例只适用于每轮由唯一一条用户消息开头的历史。

**YawnAgent 的选择**　保留 `AgentRun._context`（`agent.py:1012`）中的临时输入和纠错反馈，直接提交本轮新增记录。不能靠字符串相等去重，成员重复发出的同一句话也可能是两次投票。基线 `session.py:271` 在有上限时合并全部历史，`context.py:209–280` 又为所有轮次建索引、计算字符。适合在会话拥有唯一写入权时增量维护轮次大小，外部替换、恢复和未完成工具批次要重新确认边界。连续的用户公告、固定指令、媒体和成对工具需要共同测试。前缀变化应使依赖旧前缀的供应商续接信息失效。只要模型仍接收完整消息元组，组装和发送完整输入仍随可见历史增长，不能把留存优化宣称为整轮常数时间。

## 本轮类型、业务校验和重试由谁决定

[Pydantic AI 2.85.0](https://pypi.org/project/pydantic-ai/2.85.0/) 的[输出文档](https://pydantic.dev/docs/ai/core-concepts/output/)和[发布版重载](https://github.com/pydantic/pydantic-ai/blob/56cf3e81c8e0e9b37edaa43547492c9cde8c7a43/pydantic_ai_slim/pydantic_ai/agent/abstract.py#L669-L729)区分默认类型与本轮 `output_type`。[主线](https://github.com/pydantic/pydantic-ai/blob/57814cd773f42551d45e011dfde0a12426bcaeae/pydantic_ai_slim/pydantic_ai/agent/__init__.py#L4962-L4979)复用默认结构，动态类型重新构建结构，若存在固定输出校验器则拒绝更换类型，防止旧校验器收到不同形状的数据。

[Issue 4385](https://github.com/pydantic/pydantic-ai/issues/4385)讨论文本和输出工具给校验器的重试次数不一致。[主线计数](https://github.com/pydantic/pydantic-ai/blob/57814cd773f42551d45e011dfde0a12426bcaeae/pydantic_ai_slim/pydantic_ai/_agent_graph.py#L1765-L1791)区分全局输出重试和单工具限额。[测试](https://github.com/pydantic/pydantic-ai/blob/57814cd773f42551d45e011dfde0a12426bcaeae/tests/test_agent.py#L17000-L17067)把工具上限设为 5、输出上限设为 2，验证校验器看到 0、1、2 次，耗尽后抛出专门的异常。[PR 15863](https://github.com/pydantic/pydantic-ai/pull/15863)给出了让宿主免于匹配异常文本的动机。

**YawnAgent 的选择**　沿用 `session.py:191–261` 的泛型重载，将类型、规则、提示和修正上限一起放进 `Structured[T]`。`tools.py:301–375` 只缓存最多 64 份静态结构，动态校验器按任务传入。一次业务失败只消耗一份修正额度，修正轮同时消耗模型预算，工具保持关闭，恢复后沿用已用次数。继续区分 `invalid_output`、`invalid_calls` 和 `budget`，不增加另一套输出工具和异常继承树。代价是结构化结果要等完整校验后才可交付，业务需要提供可公开的规则提示。

## 同一成员忙时，新消息能否算已处理

[AgentScope 2.0.13](https://pypi.org/project/agentscope/2.0.13/) 的[实验性 TeamPipeline](https://docs.agentscope.io/en/versions/2.0.13/building-blocks/pipeline/team)由负责人委派，成员独立推理，只把最终答复作为工具结果交给负责人。[发布版](https://github.com/agentscope-ai/agentscope/blob/2a736ad65c8be91f59717bb6093af0d8f7633a98/src/agentscope/pipeline/_team_pipeline.py#L291-L416)和[主线](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/src/agentscope/pipeline/_team_pipeline.py#L375-L475)都按成员分组，并发执行各组，组内按顺序执行。[测试](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/tests/pipeline_team_test.py#L1209-L1297)检查等待审批期间同一成员的下一项不能抢先。

发布后合入的 [PR 4697](https://github.com/agentscope-ai/agentscope/pull/4697)处理了上一轮停止信号延迟到达的问题。[主线](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/src/agentscope/pipeline/_team_pipeline.py#L240-L261)先匹配当前等待中的 `reply_id`。[测试](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/tests/pipeline_team_test.py#L924-L969)重发 A 的中断后，B 仍能审批和继续。另有 [SteeringReceipt](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/src/agentscope/middleware/_steering_queue.py#L92-L129)区分接收与注入。[PR 4005](https://github.com/agentscope-ai/agentscope/pull/4005)和[测试](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/tests/middleware_steering_queue_test.py#L20-L62)要求重复确认整批失败，提前关流要归还未消费的输入。

OpenAI 主线的[进程内输入队列](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/src/agents/run_input_queue/in_memory.py#L46-L84)把在途消息也计入条数和字节数，在确认容量后才发出打断信号。其[运行中工具测试](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/tests/test_run_input_queue.py#L913-L943)要求工具完成一次、结果在先、新输入在后。[队满测试](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/tests/test_run_input_queue.py#L1024-L1043)要求拒绝新增消息时不额外重启推理。

**YawnAgent 的选择**　长期成员保留独立会话，临时 `child` 只继承受限能力和共享账户。空闲公告走会话提交，进行中的补充走 `steer` 和 `Receipt`。同一成员的请求串行，不让慢成员占住所有可用名额。跨越异步授权等待后，要再次匹配会话实例、运行和有效期。成员名可复用，不能用名字把旧请求接到新会话。放弃强制负责人模型、隐式广播和独立消息总线。代价是宿主必须明确接收者、排队上限、过期和重投策略。

| 可观察的事实 | 宿主仍不能推断的事项 |
|---|---|
| 消息进入队列，或已提交到空闲成员历史 | 模型已经收到这条输入 |
| `in_context`，输入已装入待请求上下文 | 远端已成功返回 |
| 普通消息的 `processed`，相应请求已经过运行时检查 | 模型采纳了建议，或业务结果已生效 |
| 成员完成，宿主复核身份和当前权限 | 外部写入已成功，或收件人已看到 |
| 宿主事务已提交，或确切结果已由宿主确认送达 | 其他系统也有相同提交结果 |

取消、撤销、暂停的回执表示控制动作生效。它们无需发给模型。事件可用于观测，不能充当交付凭证。

## 慢消费者、重复取消和资源释放

OpenAI 主线的[流事件队列](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/src/agents/result.py#L776-L786)默认构造 `asyncio.Queue`，该队列自身没有容量上限。[清理实现](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/src/agents/result.py#L1438-L1461)和[回归测试](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/tests/test_cancel_streaming.py#L692-L760)将取消传播与资源释放顺序分开，测试在清理未放行时确认读者任务仍未结束。AgentScope 的 [PR 4396](https://github.com/agentscope-ai/agentscope/pull/4396)与[发布版清理](https://github.com/agentscope-ai/agentscope/blob/2a736ad65c8be91f59717bb6093af0d8f7633a98/src/agentscope/pipeline/_team_pipeline.py#L365-L378)则保护成员善后免受第二次取消打断。

**YawnAgent 的选择**　保留 `AgentRun.stream` 的有界队列，早退先断开生产端，再用 `cancel_and_join` 等待子任务退出。代价是慢消费者会增加运行时间，无法合作取消的阻塞函数会延长清理。同步观察回调必须短，持久化不能靠丢失也无妨的事件订阅者完成。模型、工具如果为了追踪保存请求，回调也须在所属调用退出后解除对运行对象的引用。

这两类边界在本机 Python 3.10 的基线均可单独复现。

- `agent.py:433–445` 在异步 `current()` 之前检查会话代数。让 `mark_delivered` 停在授权等待，执行 `session.clear()` 后放行，旧消息回执仍被置为已送达。复核应放在最后一次异步等待之后。
- `agent.py:878–900,1048–1064` 将绑定的 `_publish` 传入模型请求。离线模型保留最后一次流式请求，退出流并删除外部运行及观察者引用后，垃圾回收仍可通过弱引用读到观察者。释放模型缓存的请求后观察者才消失。只清空消息列表无法切断这条引用链。

## 同步一批决定时如何保留部分成功

[LangGraph 1.3.6](https://pypi.org/project/langgraph/1.3.6/) 的[检查点文档](https://docs.langchain.com/oss/python/langgraph/checkpointers)说明同一步每个节点可分别保存结果。[发布源码](https://github.com/langchain-ai/langgraph/blob/2d0dc8c66c5b11e74e58dbe7fa01a09b28158d26/libs/langgraph/langgraph/pregel/_loop.py#L492-L571)和[主线](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/langgraph/pregel/_loop.py#L492-L571)按任务标识登记写入，`exit` 模式延后保存。[恢复测试](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/tests/test_pregel.py#L936-L1032)中一个节点成功，同伴失败后再试，成功节点仍只执行一次。[PR 9314](https://github.com/langchain-ai/langgraph/pull/9314)说明把已加载的结果再按新位置写回可能重复应用。[主线退出保存](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/langgraph/pregel/_loop.py#L589-L609)只提交本次实际写过的任务。

**YawnAgent 的选择**　固定成员用 `Team.collect(on_result=...)`，存在动态依赖时才使用 `run_team` 的 `settle`。宿主用任务、阶段和成员身份定位决定，存下已完成成员的新历史、已决项和共享账户。未决成员沿用上次已提交历史，恢复只调度未决项。每个成员完成即写盘会增加事务数，换来更少的重复推理。固定批次无需引入整张执行图或重放日志。

[Issue 8039](https://github.com/langchain-ai/langgraph/issues/8039)讨论了进程突然退出时的写入顺序，仍属上游讨论。上述测试只模拟节点失败。对外部副作用，YawnAgent 应在派发前登记操作编号，完成后保存结果，未知状态由宿主对账。`Checkpoint.load` 的 `claim` 必须由宿主原子实现，接管后还需在提交时校验持有者版本。检查点不能承诺远端恰好执行一次。

## 怎么把整支队伍交给新进程

[AutoGen AgentChat 0.7.5](https://pypi.org/project/autogen-agentchat/0.7.5/) 的[状态教程](https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/tutorial/state.html)和[设计讨论](https://github.com/microsoft/autogen/pull/4436)将成员与团队状态一起保存。[发布版轮询管理器](https://github.com/microsoft/autogen/blob/83afbf5857aac683340d4c692194e548b1e8edda/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_round_robin_group_chat.py#L58-L81)保存当前轮次与下一位发言者索引。[主线](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_base_group_chat.py#L766-L824)按成员名依次取样，明确提示运行时取样可能不一致。[新团队恢复测试](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/tests/test_group_chat.py#L521-L564)比较成员上下文和管理器轮次。

[Issue 8451](https://github.com/microsoft/autogen/issues/8451)报告了另一条路径的风险。[选择器恢复代码](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_selector_group_chat.py#L124-L145)向现有模型上下文追加消息。在新实例上通过恢复测试，不能证明反复装载到旧实例也不会重复。

**YawnAgent 的选择**　优先在静止点导出，或使用同一修订号下的已提交成员数据。用 `scope` 和共享账户标识绑定新会话。名单可变时，业务保存稳定席位和阶段，恢复时验证规则、模型目标、工具绑定和实时授权。OpenAI 的[审批接口](https://github.com/openai/openai-agents-python/blob/33b7879b7a724fa2a3d7e7196e519b3d62de728d/src/agents/run_state.py#L1762-L1777)允许记住针对特定智能体的工具批准，YawnAgent 在权限可变的宿主中应重新授权。整体快照仍需序列化保留数据，频繁保存时应由宿主只更新变化的成员。宿主独占恢复存档、事务和对外投递，成员或观众只能获得各自获准的投影。

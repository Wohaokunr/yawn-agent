# rc5 恢复、投递与协作边界

2026-12-31 核对 PyPI 正式版及五个项目的主线。按 PyPI 提供的 SHA-256 校验 wheel，在内存中读取相关实现，Pydantic AI 使用同版本 `pydantic-ai-slim`。源码和测试链接固定到读取时的 Git 提交。测试用来确认设计意图和断言范围，未在本机执行上游测试，也未比较跨框架性能。上一轮结论见 [rc4 对照研究](frameworks.md)。

本轮聚焦一个连续故障场景。模型提出一批调用，首项已经执行，第二项由外部完成，第三项等待批准。宿主交回答复后，程序可能在复核、回填、保存或投递期间再次停止。此时需要分别判断哪些答复仍然有效、哪些调用已有结果、哪一方有权接受结果。

## 审批人看到的参数与工具接收的参数

[Pydantic AI 2.85.0](https://pypi.org/project/pydantic-ai/2.85.0/) 的[延迟工具文档](https://pydantic.dev/docs/ai/tools-toolsets/deferred-tools/)区分授权和外部执行。[PR 13693](https://github.com/pydantic/pydantic-ai/pull/13693)指出模型原文可能与校验后的行为不同。[主线 DeferredToolRequests](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/pydantic_ai_slim/pydantic_ai/_deferred.py#L65-L85)同时保留模型提案和按调用 ID 索引的 `validated_args`，后者包含默认值与校验钩子的改写。[外部工具测试](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/tests/test_deferred_validated_args.py#L207-L219)同时断言原始 URL 和规范化 URL。

这种表示便于展示，但仍有边界。[排除字段测试](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/tests/test_deferred_validated_args.py#L263-L295)中，审批字典没有嵌套的 `dry_run`，工具实际拿到了该值。未经过校验的流式结束路径可能没有该字典，非确定性校验钩子还可能在恢复时改变结果。

YawnAgent 的 [批次预检](../../src/yawn_agent/batch.py)已将标准工具补齐默认值后的参数交给 `Invocation.arguments`。审批提示应按业务影响从这里选择允许展示的字段。资源身份、版本、授权主体等可能来自注入的上下文，应另行绑定到 `Wait.reference`。恢复时重新执行策略并核对原审批。保留原提案和审批依据即可，检查点再复制一份完整参数会扩大敏感数据范围，也不能证明目标资源仍有效。

类型方面，Pydantic AI 用 [run 的两组签名](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/pydantic_ai_slim/pydantic_ai/agent/abstract.py#L670-L729)分别推断静态输出和单次覆盖类型。[恢复测试](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/tests/test_agent.py#L5674-L5699)要求恢复取得新的执行 ID，保留旧消息来源。YawnAgent 沿用[会话输出推断](../../src/yawn_agent/session.py)，`AgentResult[T]` 的类型参数只约束成功值，待办通过 `waiting` 提供。跨恢复累计用量归属同一 `task_id`，每次执行有独立 `run_id`。结算时不能逐次相加累计值。

## 部分答复需要明确的所有者

[OpenAI Agents SDK 0.30.0](https://pypi.org/project/openai-agents/0.30.0/) 的[故障恢复文档](https://openai.github.io/openai-agents-python/human_in_the_loop/#recovering-after-a-crash)要求宿主保存可信状态、排他认领并核对外部操作。[PR 6479](https://github.com/openai/openai-agents-python/pull/6479)涉及父任务和子任务同时持有审批的情形。部分拒绝后，旧的待办和子任务再次发布的待办可能重复。

[主线合并逻辑](https://github.com/openai/openai-agents-python/blob/f608b22132b08b390016043a27e34cbe3ffccbfb/src/agents/run_internal/turn_resolution.py#L3474-L3505)在子任务发布了新的结果后才移除其旧审批。失败时返回的执行中检查点不能替代已发布结果。[测试](https://github.com/openai/openai-agents-python/blob/f608b22132b08b390016043a27e34cbe3ffccbfb/tests/test_tool_approval_call_id_reuse.py#L1169-L1209)拒绝一个分支的 `alpha` 并批准父任务后，两个分支的 `beta` 仍各保留一项。经 JSON 往返，逐次批准后各执行一次。这需要跟踪嵌套所属关系，已有歧义的历史也难以自动纠正。

同一批次内，[Pydantic AI 的恢复入口](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/pydantic_ai_slim/pydantic_ai/_agent_graph.py#L2338-L2386)检查上次模型响应之后的工具回填，已有结果的调用标为跳过，拒绝覆盖，再直接进入工具处理。[剩余请求计算](https://github.com/pydantic/pydantic-ai/blob/89b3fac60bb227f6222f7f096e770dbc0b277875/pydantic_ai_slim/pydantic_ai/_deferred.py#L164-L177)同步筛除已答项的元数据和参数。按历史重建要求保留相关消息及调用标识。

YawnAgent 只需一个 [Batch](../../src/yawn_agent/batch.py) 持有当前批次。对外按 `Pending.id` 接收答复，内部按当前提案 ID 关联。恢复时先接管未结算的提案和已提交答复，再发出 `resumed`。预检尚未发生时保留全部待处理项，预检后按已计入的调用位置计算余项。工具完成但未回填时，还要检查 [WriteReceipt](../api/recovery.md#writereceipt)。只数回填条目会误判写入。各成员独立保存审批，无需把多个子任务的审批再复制到父任务。

## 同一项再次恢复与下一项首次恢复

[LangGraph 1.3.6](https://pypi.org/project/langgraph/1.3.6/) 的[中断文档](https://docs.langchain.com/oss/python/langgraph/interrupts)说明恢复会从节点起点重新执行。[PR 9574](https://github.com/langchain-ai/langgraph/pull/9574)讨论过期答复的识别，[PR 9589](https://github.com/langchain-ai/langgraph/pull/9589)处理单节点连续中断的标识。主线 [interrupt](https://github.com/langchain-ai/langgraph/blob/0c679ad980faf1102a74e78e9ac975061f06debc/libs/langgraph/langgraph/types.py#L1094-L1118)按顺序取已保存答复，用命名空间和已答数量区分下一项。[内部重试](https://github.com/langchain-ai/langgraph/blob/0c679ad980faf1102a74e78e9ac975061f06debc/libs/langgraph/langgraph/pregel/_retry.py#L565-L579)只重置读取计数器。[严格校验](https://github.com/langchain-ai/langgraph/blob/0c679ad980faf1102a74e78e9ac975061f06debc/libs/langgraph/langgraph/pregel/_loop.py#L1071-L1109)需显式启用，作用范围还受嵌套调用、检查点是否已被替代等条件限制。

[顺序测试](https://github.com/langchain-ai/langgraph/blob/0c679ad980faf1102a74e78e9ac975061f06debc/libs/langgraph/tests/test_strict_resume.py#L236-L272)要求第二项拒绝第一项的旧 ID。[失败测试](https://github.com/langchain-ai/langgraph/blob/0c679ad980faf1102a74e78e9ac975061f06debc/libs/langgraph/tests/test_strict_resume.py#L322-L359)区分了节点内部重试沿用原答复和恢复抛错后再次提交答复。按序回放要求中断顺序稳定，节点内中断之前的写入还需业务幂等。

YawnAgent 只重建待处理批次。一次领取消耗一个 `Checkpoint.id`，同一外部操作继续使用原 `Pending.id`。已经答复的项拒绝覆盖。配置结果投影且中断时仍有未处理原文，后继检查点用 `redeliver=True` 要求宿主按同一 ID 重交原结果，禁止再次执行写操作。撤权后只允许保留必要的对账事实。详见[恢复中断测试](../../tests/test_resume_interruptions.py)。本地恢复点没有自动跨进程持久化，进程终止后的接管还依赖宿主已成功提交的版本和外部操作记录。

## 后台写入与唤醒失败

[AgentScope 2.0.13](https://pypi.org/project/agentscope/2.0.13/) 的[发布说明](https://docs.agentscope.io/en/versions/2.0.13/release-notes)和[发布版实现](https://github.com/agentscope-ai/agentscope/blob/2a736ad65c8be91f59717bb6093af0d8f7633a98/src/agentscope/app/middleware/_tool_offload_middleware.py#L420-L453)显示后台工具完成后由异步任务投递并唤醒会话。[PR 3459](https://github.com/agentscope-ai/agentscope/pull/3459)涉及后台结果交付失败，[PR 4709](https://github.com/agentscope-ai/agentscope/pull/4709)涉及已删除会话与后台工作的竞态。

[主线实现](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/src/agentscope/app/middleware/_tool_offload_middleware.py#L264-L337)增加了独立的投递函数。已构建的载荷可复用，释放锁后再退避，配置存储时重新核对会话和代次。只有确认尚未开始入队才重试。[测试](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/tests/tool_offload_middleware_test.py#L850-L905)验证获取锁失败可重试两次、取消立即传出、入队后唤醒失败不再追加、代次变化停止投递。这些重试细节不能直接归入 2.0.13。开始写入后出现异常仍可能需要核对目标系统。

YawnAgent 的 [Team](../../src/yawn_agent/team.py)用会话对象和代次确认席位，退出后同名加入也不能继承旧任务。[Receipt](../api/runtime.md#receipt)仅跟踪进程内输入消费和宿主确认的交付。宿主需要跨进程交付时，应把业务决定、去重键和待发记录一起提交。发送后确认失败，应查询原投递或按目标服务支持的幂等键处理。框架不另建常驻消息总线，也不根据模型成功推断平台已经接收。

## 成员调度与信息可见性

[AutoGen AgentChat 0.7.5](https://pypi.org/project/autogen-agentchat/0.7.5/) 的 [GraphFlow 文档](https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/graph-flow.html)与 [PR 6333](https://github.com/microsoft/autogen/pull/6333)将执行顺序与消息选择分开。[主线 MessageFilterAgent](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/src/autogen_agentchat/agents/_message_filter_agent.py#L154-L184)针对每个来源筛选消息，可取最早或最近若干条，普通和流式路径共享实现。[过滤测试](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/tests/test_group_chat_graph.py#L1111-L1174)覆盖空规则和序列化恢复，[协作测试](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/tests/test_group_chat_graph.py#L1274-L1290)验证不同成员接收的条数不同。

每条来源规则扫描一次消息，按规则顺序合并可能改变跨来源时序。来源也无法独立表达资料版本和当前访问权。YawnAgent 保留 [Team.collect](../api/team.md) 的逐成员 `context`，会变更的公共资料按版本取用，加入时只提供当前获准的背景。只有需要长期记住的通知才通过 `tell(..., to=[member])` 定向写入。工具提案和回填应整体保留。公共资料变化不会自动删除已写入的旧历史，宿主仍需清理已失效内容及摘要。

同步 `on_result` 接受决定前核对资料版本，失效时返回 `False`。接受时可用 `snapshot(only=[member])` 将该成员增量与业务决定、消息消费位置和共享预算一起保存。这里的增量粒度是成员，单个成员仍导出完整保留历史。恢复只重新调度未接受的决定，宿主还须校验保存版本以排除旧实例覆盖。

## 原生请求的成本与退出边界

接入原生协议时，框架能控制的最后一步取决于传输实现。OpenAI Python 3.74.1 将 [extra_body 放入 extra_json](https://github.com/openai/openai-python/blob/v3.74.1/src/openai/_base_client.py#L2659-L2660)，构建请求时[合并字段](https://github.com/openai/openai-python/blob/v3.74.1/src/openai/_base_client.py#L751-L755)，[同名键以后者为准](https://github.com/openai/openai-python/blob/v3.74.1/src/openai/_base_client.py#L2834-L2843)。本地离线复核中，余量 9、输入预留 4 算出的输出限额 5 会被扩展字段中的 99 覆盖。推理库 0.1.14 在编码有限额的请求时拒绝冲突字段。自定义传输仍须遵守相同约定。

受计量的 SDK 请求禁用内部重试，让显式重试和回退各自经过访问复核与尝试计数。适配器的 `tests/test_recovery_usage.py` 区分发送前拒绝、开始尝试后用量未知、借用连接超时但已报告部分用量。尝试次数不能证明远端实际收到的次数。输入预留也无法保证真实总用量绝不超额。

[Python 3.10 的 shield](https://docs.python.org/3.10/library/asyncio-task.html#shielding-from-cancellation)只保护被等待的任务，调用方仍会收到取消。推理库关闭流和连接池时保留清理任务引用，重复取消下先等待关闭完成再传播取消。退出时间取决于资源自身的关闭行为，不能同时承诺不合作的连接能够按请求期限释放。

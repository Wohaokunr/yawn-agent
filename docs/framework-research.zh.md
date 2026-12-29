# 多智能体运行与恢复的设计取舍

2026-12-29 核对 PyPI 正式版、对应 Git 标签、各项目的 `main` 以及官方文档。下文的主线和测试链接固定到核对时的提交。上游测试只做源码审阅，未执行。YawnAgent 的比较基线为 `0.7.0rc1`（`1d61e58`），下文的取舍是设计建议。

## 谁可以看见成员的结果

[AgentScope 2.0.13](https://pypi.org/project/agentscope/2.0.13/) 的 [TeamPipeline](https://docs.agentscope.io/en/versions/2.0.13/building-blocks/pipeline/team) 让成员在独立上下文工作。同一成员顺序处理委派，不同成员可并发。负责人只收到最终结果，宿主事件流还能看到成员事件。对照[发布源码](https://github.com/agentscope-ai/agentscope/blob/v2.0.13/src/agentscope/pipeline/_team_pipeline.py#L291-L416)、[主线](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/src/agentscope/pipeline/_team_pipeline.py#L375-L516)与[同一成员暂停期间的排队测试](https://github.com/agentscope-ai/agentscope/blob/818e574b50e29e6336da88c00e70a3e049cb0e19/tests/pipeline_team_test.py#L1209-L1297)。

保留成员独立会话和确定的结果顺序。长期参与者需要跨轮记忆，放弃默认每轮清空以及强制负责人模型派单。YawnAgent 的 `AgentRun.child` 为一次委派创建空会话，并继承父级的事件回调（`agent.py:135–184`）。它适合受限委派。长期成员应单独绑定会话，收集结果与公开发言分开，事件订阅者也须遵守接收范围。

## 谁决定本轮输出及错误反馈

[Pydantic AI 2.85.0](https://pypi.org/project/pydantic-ai/2.85.0/) 用 [run 重载](https://github.com/pydantic/pydantic-ai/blob/v2.85.0/pydantic_ai_slim/pydantic_ai/agent/abstract.py#L669-L735)从本轮 `output_type` 推导结果类型。有固定输出校验器时，[主线实现](https://github.com/pydantic/pydantic-ai/blob/57814cd773f42551d45e011dfde0a12426bcaeae/pydantic_ai_slim/pydantic_ai/agent/__init__.py#L4964-L4983)拒绝切换类型。[输出文档](https://pydantic.dev/docs/ai/core-concepts/output/)和[校验重试测试](https://github.com/pydantic/pydantic-ai/blob/57814cd773f42551d45e011dfde0a12426bcaeae/tests/test_agent.py#L595-L627)展示了显式请求修正和限制次数。

让 `Structured[T]` 一起携带类型与业务校验规则，通过本轮参数传递泛型。旧版 `tools.py:292–331` 已区分结构错误，却将业务失败全部压成根路径。建议只允许宿主指定可公开的字段路径、规则和提示，禁止自动转发异常原文或模型提交的值。沿用现有修正轮关闭工具的约束（`agent.py:780`），不增加独立的重试执行器或 Pydantic 依赖。

## 哪些输入应该留在会话

[OpenAI Agents SDK 0.30.0](https://pypi.org/project/openai-agents/0.30.0/) 的[会话文档](https://openai.github.io/openai-agents-python/sessions/)允许定制模型输入。[发布源码](https://github.com/openai/openai-agents-python/blob/v0.30.0/src/agents/run_internal/session_persistence.py#L576-L604)与[主线](https://github.com/openai/openai-agents-python/blob/c9fa045db0f90f7a32cdf2004fef678fb5225a2c/src/agents/run_internal/session_persistence.py#L724-L751)分别返回模型输入和待追加记录。[重复历史测试](https://github.com/openai/openai-agents-python/blob/c9fa045db0f90f7a32cdf2004fef678fb5225a2c/tests/memory/test_session.py#L805-L836)在回调重复插入旧消息后三轮只保留六条记录。

旧版 `agent.py:903–904,1565` 将纠错提示加入待提交列表。将提示与本轮附加上下文放在构造请求的路径，避免提交后再按文本比对、深拷贝或去重。另据[审批文档](https://openai.github.io/openai-agents-python/human_in_the_loop/)和[授权实现](https://github.com/openai/openai-agents-python/blob/c9fa045db0f90f7a32cdf2004fef678fb5225a2c/src/agents/run_state.py#L1762-L1780)，SDK 可选择记住审批决定。成员权限会变化，放弃持久化长期放行决定，恢复后重新绑定并检查实时授权。

## 同批只有一部分成员完成怎么办

[LangGraph 1.3.6](https://pypi.org/project/langgraph/1.3.6/) 的[检查点文档](https://docs.langchain.com/oss/python/langgraph/checkpointers)解释了同一执行步内按任务保存已完成写入的机制。[发布源码](https://github.com/langchain-ai/langgraph/blob/1.3.6/libs/langgraph/langgraph/pregel/_loop.py#L492-L568)和[主线](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/langgraph/pregel/_loop.py#L492-L568)记录任务标识。[恢复测试](https://github.com/langchain-ai/langgraph/blob/5069018864d5f07dd862dce5deceed63de5523da/libs/langgraph/tests/test_pregel.py#L936-L1033)断言同伴失败后再次执行，先成功的节点仍只运行一次。

复用 `run_team` 的成功结果提交点（`team.py:153`），让宿主按任务、阶段和成员保存已决结果。重启只调度未决项。外部写入若尚未确认，须按操作标识对账。单靠本地快照无法证明远端是否已经执行。无需引入图执行器、通道或重放语言。

## 恢复需要哪些状态

[AutoGen AgentChat 0.7.5](https://pypi.org/project/autogen-agentchat/0.7.5/) 的[状态文档](https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/tutorial/state.html)展示了团队状态导出。[发布版轮询管理器](https://github.com/microsoft/autogen/blob/python-v0.7.5/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_round_robin_group_chat.py#L58-L81)保存当前轮次和下一位发言者的索引。[主线团队实现](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/src/autogen_agentchat/teams/_group_chat/_base_group_chat.py#L748-L824)按成员名保存并警告运行中取样可能不一致。[重建测试](https://github.com/microsoft/autogen/blob/8390985108cb1e3881f5f7297765758d8ad2540c/python/packages/autogen-agentchat/tests/test_group_chat.py#L521-L565)同时比较成员上下文及管理器状态。

旧版 `Checkpoint` 记录共享账户标识和本次任务消耗（`checkpoint.py:99–132`），整局消耗另存在 `SharedBudget`（`budget.py:27–42`）。建议宿主在一致的提交点把成员私有快照、共享账户、公共记录、名单、阶段和待决事项原子保存。名单变动时用稳定成员标识定位下一位，避免只凭旧数组下标继续。原始快照仅供获授权的宿主恢复，禁止作为公共记录直接展示。

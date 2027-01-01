# 升级到 0.7.0rc10

这次需要一起升级 YawnAgent 和 YawnInference。独立的 `yawn-agent-inference` 已并入 Agent。MCP 仍然单独安装。只接入自有异步模型的应用可以继续单装核心。

## 从 PyPI 安装

在新环境中执行下面的命令可以复现本次发布的版本组合。

```bash
python -m pip install "yawn-agent[inference]==0.7.0rc10" "yawn-inference==0.1.16rc1"
```

只用自定义模型时执行 `python -m pip install yawn-agent==0.7.0rc10`。只用独立推理时执行 `python -m pip install yawn-inference==0.1.16rc1`。

## 安装本地候选包

两个源码仓库放在同一父目录。在 `yawn-agent` 根目录执行以下命令，用一个空虚拟环境的 Python 安装。若要验证本地构建，请在全新环境使用刚生成的 wheel 文件路径，避免同版本的公开包参与选择。

```bash
uv build --out-dir dist/rc10
uv build ../yawn-inference --out-dir ../yawn-inference/dist/rc1
python -m pip install --no-index --no-deps dist/rc10/yawn_agent-0.7.0rc10-py3-none-any.whl
```

最后一行只安装核心。需要推理时用下面这条命令替代最后一行，允许安装 SDK 等依赖。

```bash
python -m pip install "dist/rc10/yawn_agent-0.7.0rc10-py3-none-any.whl[inference]" ../yawn-inference/dist/rc1/yawn_inference-0.1.16rc1-py3-none-any.whl
```

从部署清单删除 `yawn-agent-inference`，重建锁文件和安装环境。旧发行包不会由新包自动卸载。自建 wheel 仓库还要替换哈希并验证实际导入来自预期环境。两种安装均支持 Python 3.10 至 3.x。

## 业务代码

| 旧写法 | 现在 |
| --- | --- |
| `client = Client({"default": route})`、`model = InferenceModel(client)`、`agent = Agent(model=model)` | 一次任务直接用 `agent = Agent(model=route)`。同样适用于 `Team` 和 `Simulation` 的默认模型。成员自带的模型优先 |
| `from yawn_agent_inference import openai_model` | 移除工厂及包裹任务的上下文，直接传入 `Route` |
| `from yawn_agent_inference import InferenceModel` 或其他转换函数 | 改为 `from yawn_agent.integrations.inference import InferenceModel`。其余七个名字也都位于[同一个模块](../api/inference.md) |
| 为显示文本手动创建 `AgentRun` | `await agent.run(message, on_text=display)`。`chat.run`、`chat.turn` 同样接受异步回调。事件流仍用 `AgentRun.stream` |
| `trace = await sim.run(100)` | 先 `await sim.run(100)`，需要导出时再 `trace = sim.snapshot()`。`run` 现在返回 `None`，查进度只读 `sim.step`，当前世界读 `sim.state` |
| 同一个借用的 `Endpoint` 处理重叠请求 | 每个在途交换单独构造，复用底层 SDK 或 `Client`。重叠调用会返回 `endpoint_busy` 错误 |

独立任务只在真正调用模型时建连接，任务结束、等待审批、异常和取消时关闭。会话保存历史，每次独立 `run` 重新绑定。需要跨任务复用时，在服务启动时进入 `Client` 上下文，将 `InferenceModel(client)` 传给定义，停服先排空任务再退出。见[服务接入](../guide/advanced.md)。自定义 `Model` 仍用实例的 `async def complete(request)`。原生请求、`RunPlan` 和 `replay_batch` 仍可用。推理侧新增 `await complete(route, request)`，对冲突的扩展字段、未声明的指定工具和不支持的模态会提前拒绝，部分协议降级发出警告。

## 已存数据

- 已声明稳定版本的工具沿用原绑定摘要算法。保持工具名、版本、参数、隐含上下文、读写性质、分组和审批配置，用原来的授权范围和预算恢复。语义有变就升级版本，旧任务交由旧实现收尾或由宿主审核迁移。
- 未显式声明版本时，绑定只对当次注册有效。保存会话或序列化检查点会提示工具名。新绑定带 `local:`，不要给旧记录补前缀或替换摘要。先在原环境完成或对账未决操作，之后用 `@tool(version="1")` 建立新的可恢复会话。无法证明原绑定时不能自动重放。
- 保留原快照与检查点的校验、审批和单次领取条件。按原所有者恢复共享账本一次，重新注入模型和权限检查。原始 SDK 私有续接、密钥、连接、锁和运行中的任务不属于可保存状态。已发写入结果不明时先查目标系统。
- 模拟记录保留完整帧。使用相同的世界规则、初值、种子、成员顺序、通信模式和预算创建新实例，调用 `sim.replay(record)`，再按需 `await sim.run(n)`。对旧记录先做重放核对，不允许用不同规则静默修正。

## 关联项目清单

以下定位来自重构时读取的工作区，未修改这些项目。迁移需同时处理业务源码、动态导入和部署校验。

### YawnBot

1. `deploy/ai/requirements.txt:2–4` 原为适配包 rc4、Agent rc7 与推理库 0.1.15。改为两件候选 wheel 和各自实际 SHA-256。保留无额外包名的两个独立锁条目，安装器按名称定位模块。`deploy/ai/install.py:32` 不能用 `if package.requires` 判断核心是否零依赖。解析每条 PEP 508 要求，在空 extra 下检查生效项，同时只允许预期的 inference 可选项。保留版本、真实导入路径及 MCP 独立性检查。
2. `src/bootstrap/features.py:75` 的可选组件探测改为 `yawn_agent.integrations.inference`。`src/plugins/yawn_rpg/engine.py:2272–2274` 同时替换导入和缺失模块名判断。区分缺少可选包和包内部导入失败。
3. `src/integrations/inference/llm.py:23,608,665,683` 的 `UsageFields`、`usage_fields`、`InferenceModel` 改导入。保留自有队列和单请求 `Endpoint`，维持 `InferenceModel(endpoint, route=task).complete(body)`，避免重复管理重试和计量。
4. 在 `src/integrations/agent/` 下更新 `group/dialogue.py:35`、`private/turn_loop.py:21`、`private/tasks/worker.py:41` 的 `replay_batch` 和 `private/model.py:11` 的 `provider_reply`、`usage_fields`。原生 `RunPlan`、完整工具批回填和消息交付检查继续使用原来路径。
5. 更新 `tests/optional_host.py`、`test_agent_runtime_boundary.py`、`test_integration_boundaries.py`、`test_layer_dependencies.py` 的模块阻断、发行包计数和安装输出断言。同步 `test_rpg_regressions.py` 的缺包注入、`test_native_inference.py`、`test_openai_protocols.py`、`test_group_delivery_path.py` 及 `test_telegram_group_*.py` 的导入。对缺包启动、群聊、私聊、RPG 和重试回填分别做针对性回归。

### yawn_test

`pyproject.toml:7–10` 删除单独适配包，更新两件依赖和锁。`main.py:6,17–19,67` 可以直接将 `route` 传给 Agent。`lessons/lesson_model.py:8,25–26` 删除手动 Client 和适配器，将公共配置直接交给 `lessons/01_session.py`、`02_tool.py`、`03_basket.py`、`team_demo.py`。只从环境读取凭据。保留每个业务自己的会话和工具。

[公开导出清单](../api/surface.md) · [旧适配器变更记录](inference-adapter.md) · [上个版本迁移说明](0.7.0rc9/migration.md)

# YawnAgent 中文文档

**0.7.0rc10 预发布版** · Python 3.10 至 3.x · 核心只需标准库

从[第一段完整程序](../README.md)开始。使用在线模型时按[安装说明](releases/migration-rc10.md#从-pypi-安装)安装推理扩展。只使用自定义模型时单装核心即可。

## 按任务阅读

| 目标 | 推荐入口 |
| --- | --- |
| 第一次运行、写工具、保留多轮对话、控制预算 | [17 节使用指南](guide/README.md) |
| 查询库存后采摘，或让居民直接提交一个行动 | [果树助手](../examples/fruit.py) · [同步结算的果园](../examples/orchard.py) |
| 负责人委派、显式收集或批量并发 | [团队与调度](api/team.md) · [圆桌](../examples/roundtable.py) · [编辑部](../examples/editorial.py) |
| 多居民模拟、录制、续跑与核对 | [小镇实验](guide/town.md) · [离散模拟 API](api/simulation.md) |
| 处理审批、恢复、对账与交付 | [长期服务接入](guide/advanced.md) · [检查点与写入凭据](api/recovery.md) |
| 集成自有模型和原生历史 | [公开接口分层](api/surface.md) · [模型协议](api/model.md) · [原生宿主](api/host.md) |
| 升级原有项目 | [rc10 迁移指南](releases/migration-rc10.md) · [版本档案](releases/README.md) |

## 源码、协议与测量

- [API 完整索引](api/README.md)覆盖核心 56 个导出。[推理集成](api/inference.md)位于 `yawn_agent.integrations.inference`。[MCP 扩展](../integrations/yawn-agent-mcp/README.md)独立安装。
- [系统架构](architecture/overview.md)说明模块与数据归属。[运行生命周期](architecture/lifecycle.md)追踪实际调用、授权、预算、收尾和恢复。
- [架构取舍与来源](research/routes-rc10.md) · [本次性能对照](performance/routes-rc10.md) · [历史报告](performance/README.md) · [研究档案](research/frameworks.md)
- [变更记录](../CHANGELOG.md) · [公开导出](../src/yawn_agent/__init__.py) · [业务示例](../examples) · [回归测试](../tests) · [文档检查](../scripts/check_docs.py)

版本档案中的旧命令、源码行号和实验环境按当时版本解释。

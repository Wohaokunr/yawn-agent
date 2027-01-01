# 性能测量与原始数据

[项目文档](../README.md) · [版本档案](../releases/README.md)

| 范围 | 报告 | 样本 |
| --- | --- | --- |
| 0.7.0rc10 双仓库对照 | [连接、模拟和工具开销](routes-rc10.md) | [交替测量](data/routes-rc10.json) |
| 0.7.0rc5 综合对照 | [执行、长期会话与多成员恢复](performance-rc5.md) | [前测、后测及交替测量](data/performance-rc5.json) |
| 0.7.0rc5 安装制品 | [锚点、两万五千轮与纠偏](performance-rc5.md#安装制品补测) | [锚点](data/anchor-rc5.json) · [长期留存](data/retention-rc5.json) |
| 0.7.0rc5 状态与中断 | [故障边界](../releases/0.7.0rc5/interruptions.md) | [架构清点](data/architecture-rc5.json) · [恢复对照](data/resume-rc5.json) |
| 0.7.0rc4 综合对照 | [运行成本](performance-rc4.md) | [综合测量](data/performance-rc4.json) |
| 0.7.0rc4 长历史 | [窗口与索引](history-rc4.md) | [混合工具历史](data/performance-rc4-mixed.json) |
| 0.7.0rc4 团队 | [团队提交与恢复](../releases/0.7.0rc4/team.md) | [团队及狼人杀](data/team-rc4-samples.json) |
| 0.7.0rc3 | [性能对照](performance-rc3.md) | [常规样本](data/performance-rc3-samples.json) · [长会话](data/performance-rc3-long.json) |
| 早期基线 | [离线成本对照](performance.md) | [原始样本](data/performance-samples.json) |

比较时应同时核对源码版本、Python 解释器、输入规模、模型调用次数和业务结果。历史报告中的样本反映各自记录的环境，不能直接推算在线服务延迟。

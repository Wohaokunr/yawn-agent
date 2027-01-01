# 版本档案

[项目文档](../README.md) · [变更日志](../../CHANGELOG.md)

升级到 0.7.0rc10 先看[rc10 迁移指南](migration-rc10.md)。从 rc7 或 rc8 升级，先看[rc9 迁移指南](0.7.0rc9/migration.md)。[早期团队接口](team-migration.md)对应 rc5 至 rc7。当前规范见[系统架构](../architecture/overview.md)和 [API 参考](../api/README.md)。以下记录按对应候选版本归档。历史代码位置对应报告撰写时的源码，跨仓库证据链接需要原关联项目或本地构建目录。

| 版本 | 架构记录 | API 与迁移 | 团队协作 | 验收 |
| --- | --- | --- | --- | --- |
| 0.7.0rc10 | [路由与任务边界](../architecture/lifecycle.md) | [接口迁移](migration-rc10.md) | [官方推理集成](../api/inference.md) | [连接与回收](../../tests/inference/test_routes.py) |
| 0.7.0rc9 | [状态边界](../architecture/overview.md) | [接口迁移](0.7.0rc9/migration.md) | [调度与协作](../api/team.md) | [跨对象回归](../../tests/test_lifecycle_boundaries.py) |
| 0.7.0rc8 | [离散模拟](../api/simulation.md) | [小镇实验](../guide/town.md) | — | — |
| 0.7.0rc7 | [执行与状态](../architecture/overview.md) | [接口迁移](0.7.0rc7/migration.md) | [领取与封存](../architecture/lifecycle.md) | [恢复授权](../../tests/test_replay_grant.py) |
| 0.7.0rc6 | [模块与状态所有权](../architecture/overview.md) | [格式 3 与迁移](0.7.0rc6/migration.md) | [成员预留与接纳](../architecture/lifecycle.md#成员的预留与接纳) | [边界回归](../../tests/test_execution_boundaries.py) |
| 0.7.0rc5 | [再中断与故障注入](0.7.0rc5/interruptions.md) | [迁移说明](0.7.0rc5/migration.md) | [席位、历史及决定](../api/team.md) | [工程验收报告](0.7.0rc5/review.md) |
| 0.7.0rc4 | [架构与故障边界](0.7.0rc4/architecture.md) | [迁移说明](0.7.0rc4/migration.md) | [团队提交和恢复](0.7.0rc4/team.md) | [工程验收报告](0.7.0rc4/review.md) |
| 0.7.0rc3 | [架构记录](0.7.0rc3/architecture.md) | [API 说明](0.7.0rc3/migration.md) | [团队协作](0.7.0rc3/team.md) | — |
| 0.7.0rc2 | [架构记录](0.7.0rc2/architecture.md) | — | — | — |

各版本测量报告和原始数据统一保存在[性能目录](../performance/README.md)。

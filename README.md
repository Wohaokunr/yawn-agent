# YawnAgent

用 Python 定义任务、工具和输出。下面的程序会向模型发送一条消息。需要 Python 3.10 及以上、已设置的环境变量 `OPENAI_API_KEY` 和对应模型的访问权限。

```bash
python -m pip install "yawn-agent[inference]==0.7.0rc10"
```

[0.7.0rc10](https://pypi.org/project/yawn-agent/0.7.0rc10/) 是预发布版。上述命令会一并安装 [YawnInference](https://pypi.org/project/yawn-inference/0.1.16rc1/)。使用过独立适配包的项目请先看[迁移指南](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/releases/migration-rc10.md)。

```python
import asyncio
import os

from yawn_agent import Agent
from yawn_inference import Route

apikey = os.getenv("OPENAI_API_KEY")
if not apikey:
    raise RuntimeError("请设置 OPENAI_API_KEY")

route = Route(
    model="gpt-6-luna",
    base_url="https://api.openai.com/v1",
    key=apikey,
    api="responses",
)

agent = Agent(model=route, instructions="你是一个友善的助手。")


async def main():
    result = await agent.run("你好")
    print(result.text)


asyncio.run(main())
```

`Agent` 描述谁来做、能做什么。`run` 完成一次任务，`result.text` 是最终文本。想知道为什么没有得到答案，先看 `result.reason`。真实请求可能计费，示例模型名不代表你的账号一定可用。

## 从一个问题开始

| 想做的事 | 下一步 |
| --- | --- |
| 用函数提供可靠数据 | 给函数加 `@tool`，见[加法工具](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/examples/calculator.py) |
| 记住前几轮 | 保留 `chat = agent.session()`，在同一个会话上调用 `await chat.run(...)` |
| 边生成边显示 | 将异步显示函数传给 `on_text`，以最终结果和提交状态为准 |
| 查询库存再采摘 | [果树居民](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/examples/fruit.py)用 `@tool(writes=True)` 和会话保留写入回执 |
| 库存已经可见 | [果园模拟](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/examples/orchard.py)只要居民给出行动，世界负责验证和扣库存 |
| 写作、审稿和退修 | [编辑部](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/examples/editorial.py)按职责组织团队，以排班记录验收 |

在仓库根目录执行 `python examples/calculator.py`。各在线示例共用 [settings.py](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/examples/settings.py)，缺少密钥会明确报错。无需自己打开或关闭连接。

## 继续阅读

- [中文使用指南](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/guide/README.md)从第一次调用讲到工具、流、团队、模拟和恢复。
- [API 参考](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/api/README.md)列出签名、回调、预算与状态边界。
- [从旧适配包迁移](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/releases/migration-rc10.md)说明安装、导入路径、快照与模拟接口的变化。
- [资源生命周期](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/architecture/lifecycle.md)解释任务、连接、权限、写入和提交的先后关系。
- [可复现测量](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/performance/routes-rc10.md)区分本地开销、SDK 开销和调用次数。
- [完整文档目录](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/docs/README.md)含长期服务、研究资料与版本档案。

已有模型实现的应用只需 `python -m pip install yawn-agent==0.7.0rc10`。核心没有运行依赖。只想发送一次推理请求，可独立使用 [YawnInference](https://github.com/Wohaokunr/yawn-inference)。[MCP 扩展](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/integrations/yawn-agent-mcp/README.md)继续独立安装。

## 许可

[Apache-2.0](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/LICENSE) · [来源说明](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/ORIGIN.md) · [变更记录](https://github.com/Wohaokunr/yawn-agent/blob/v0.7.0rc10/CHANGELOG.md)

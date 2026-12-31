# yawn-agent-mcp 0.1.0rc1

[下载核心和 MCP 扩展](https://github.com/Wohaokunr/yawn-agent/releases/tag/v0.7.0rc5)

可选的本地工具客户端。仅依赖 `yawn-agent>=0.7.0rc1,<0.8`，支持 Python 3.10。核心、推理和 YawnBot 默认安装均不导入此包。

## 绑定

宿主选定可信可执行文件、工作目录、服务版本、每个工具的读写属性和权限。模型只能给已开放工具传入符合 Schema 的参数。执行端与宿主必须信任相同的资源标识。以下函数在指定目录内查询已授权日志。调用方传入自己的模型、版本化目录、绝对路径命令和权限检查。

```python
from yawn_agent import Agent
from yawn_agent_mcp import Stdio


async def investigate(model, results, command, directory):
    async def allowed(name):
        return name == "query" and await results.current()

    async with Stdio(
        "logs",
        command,
        cwd=directory,
        revision="log-query-v1",
        allow={"query": "read"},
        current=allowed,
    ) as client:
        tools = await client.tools()
        return (
            await Agent(model, tools, project=results.project)
            .session(
                scope=results.scope,
                current=results.current,
            )
            .run("根据已授权的日志定位异常。")
        )
```

服务只得到配置的命令行、工作目录和最小环境，其中 Windows 保留 SystemRoot 与 WINDIR。没有 shell、MCP 配置发现、网络传输、凭据继承或进程重启。**这不是进程沙箱。** 仅运行受信任且不派生常驻子进程的本地服务。若授权依赖账号、文件或项目，宿主必须在 `current` 及目标服务中检查这些条件，并在语义变更时更换 `revision`。需要限定参数值时，可在交给 Agent 前对已选工具调用 `restrict`。

## 行为边界

- 仅实现 MCP `2026-07-28` 的 stdio 子集。初始化用 `server/discover` 检查版本与工具能力。每个请求携带 `_meta`，逐页读取 `tools/list`，最多 16 页。一次只发送一个请求，单条响应最多 65,536 字节，默认单请求超时 5 秒。
- 公开名称为 `source__name`，服务端描述和行为提示不决定分类。未列入白名单的工具不开放。工具必须使用关闭额外字段的对象 Schema，参数约束限于核心支持的子集。仅接受一个文本块。拒绝重复名称、不支持的 Schema、非文本和结构化结果、多轮输入请求。没有订阅、并发 RPC 和旧版 `initialize` 兼容路径。每次实际调用前重新读列表并复核授权，工具变化时用 `tools()` 重新选择。
- 写工具自动进入 Agent 的 `confirm` 流程。批准后将 `ToolContext.operation_id` 置于自定义请求元数据 `xyz.yawnelle/operationId`。服务端必须自己实现持久幂等或提供可核实的目标记录。响应丢失、失败、超时、格式错误、结果过大均不能证明写入未发生。核实前保持 `unknown`，不重发。取消时尽力通知服务，关闭标准输入，宽限期后仅终止本客户端启动的进程。
- 授权检查需在数据返回及后续会话重用时仍生效。永久撤权或删除要同步清除宿主快照和引用。客户端不负责持久化业务进度。

## 为什么使用独立小型客户端

[官方 SDK 2.4.1 的 Python 约束](https://github.com/modelcontextprotocol/python-sdk/blob/v2.4.1/pyproject.toml)与[主线](https://github.com/modelcontextprotocol/python-sdk/blob/main/pyproject.toml)均为 3.11 及以上。本集成要在 3.10 环境运行，因此只实现此处列出的标准库子集。代价是必须自行核对协议变更和进程清理，无法接入 SDK 的其他传输、版本协商或身份验证功能。

协议依据包括[版本与发现](https://modelcontextprotocol.io/specification/2026-07-28/server/discover)、[stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)和[工具](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)。生命周期对照了[正式版实现](https://github.com/modelcontextprotocol/python-sdk/blob/v2.4.1/src/mcp/client/stdio.py)、[主线实现](https://github.com/modelcontextprotocol/python-sdk/blob/main/src/mcp/client/stdio.py)和[官方子进程往返用例](https://github.com/modelcontextprotocol/python-sdk/blob/v2.4.1/tests/interaction/transports/test_stdio.py)。

## 离线验收

在已安装核心和扩展 wheel 的测试环境，从 yawn-agent 仓库根目录运行 `python -m pytest -q integrations/yawn-agent-mcp/tests/test_stdio.py`。用例通过隔离临时目录内自建的 stdio 服务运行同一份 20 MiB 调查流程，复用 `Results.query`。另有审批拒绝、撤权、变更、断线、取消和响应异常用例。测试独立比较目标文件内的操作次数，关闭后检查进程退出码。未连接任何外部 MCP 服务。

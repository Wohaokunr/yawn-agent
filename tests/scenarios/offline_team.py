"""离线模型只读本轮请求，提出工具调用或回复。没有成员对象和工具执行权限。"""

import json
import re
from uuid import uuid4

from yawn_agent import ModelRequest, Reply, ToolCall


def propose(tool: str, **arguments: object) -> Reply:
    call = ToolCall(uuid4().hex, tool, json.dumps(arguments, ensure_ascii=False))
    return Reply(tool_calls=(call,), finish="tool_calls", tokens=1)


def ask(**questions: str) -> Reply:
    return propose(
        "ask_team", tasks=[{"to": n, "task": q} for n, q in questions.items()]
    )


class LevelModel:
    """测试输入中的编制和决策偏好。报价、资源状态和取舍来自实际回填。"""

    async def complete(self, request: ModelRequest) -> Reply:
        tools = {t.name for t in request.tools}
        last = request.messages[-1]
        if "find_asset" in tools:
            if last.role == "user":
                return propose("find_asset", name="潮闸")
            return Reply(json.dumps({"available": last.text != "未找到"}), tokens=1)
        if "check_power" in tools:
            return (
                propose("check_power")
                if last.role == "user"
                else Reply(last.text, tokens=1)
            )
        if "estimate" in tools:
            if last.role == "user":
                if "复用" in last.text:
                    return ask(美术="潮闸有现成资源吗？")
                return propose("estimate", mode="定制")
            if last.text.startswith("{"):
                if json.loads(json.loads(last.text)["美术"])["available"]:
                    return propose("estimate", mode="复用")
                return Reply("缺少可复用的资源", tokens=1)
            return Reply(last.text, tokens=1)

        if last.role == "user":
            return ask(程序="定制潮闸需要多少人天？", 试玩="核验供电玩法的取舍。")
        goal = next(m.text for m in request.messages if m.role == "user")
        limit = int(re.findall(r"\d+", goal)[0])
        reports = [json.loads(m.text) for m in request.messages if m.role == "tool"]
        quote = reports[-1]["程序"]
        custom = "试玩" in reports[-1]
        if quote.isdigit() and int(quote) <= limit:
            mode, days = ("定制" if custom else "复用"), int(quote)
            choice = reports[0]["试玩"]
        elif custom:
            return ask(程序="玩法不变，复用资源能否缩短工期？")
        else:
            mode, days = "暂缓", 0
            choice = "两种方案都超期" if quote.isdigit() else quote
        return Reply(
            json.dumps(
                {"mode": mode, "days": days, "choice": choice}, ensure_ascii=False
            ),
            tokens=1,
        )


class EditorialModel:
    async def complete(self, request: ModelRequest) -> Reply:
        last = request.messages[-1]
        tools = {t.name for t in request.tools}
        if "lookup" in tools:
            return propose("lookup") if last.role == "user" else Reply(last.text)
        if "撰稿" in request.messages[0].text:
            if last.role == "tool":
                return Reply("周末开放时间为" + json.loads(last.text)["资料员"] + "。")
            if "核实" in last.text:
                return ask(资料员="请核对周末开放时间。")
            return Reply("周末欢迎来馆。")
        if last.role == "user":
            return ask(作者=last.text)
        draft = json.loads(last.text)["作者"]
        if "开放时间" not in draft:
            return ask(作者="请核实开放时间，补进上版通知。")
        return Reply(draft)

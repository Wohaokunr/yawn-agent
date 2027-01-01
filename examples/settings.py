"""在线示例的唯一模型配置。"""

import os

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

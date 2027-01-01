"""Seeded decisions used only for the deterministic forest regression."""

import json
from random import Random

from yawn_agent import ModelRequest, Reply


class Offline:
    """Seeded sampling of local legal moves. No roles, story or model service."""

    def __init__(self, seed: int):
        self.seed = seed

    async def complete(self, request: ModelRequest) -> Reply:
        view = json.loads(request.messages[-1].text)
        seen = view["seen"]
        actions = seen["actions"]
        key = f"{self.seed}:{view['name']}:{view['step']}"
        rng = Random("action:" + key)
        options = [*actions, "wait"]
        hungry = seen["hunger"] >= seen["hungry_at"]
        if hungry:
            options += [a for a in ("pick", "eat", "take") if a in actions] * 4
        verb = rng.choice(options)
        target = rng.choice(actions.get(verb, [""]))
        intent = {
            "goal": "找食物" if hungry else "自由活动",
            "plan": f"{verb} {target}".strip(),
            "action": verb,
            "target": target,
            "steps": seen["distances"][target] if verb == "go" else rng.randint(1, 3),
        }
        speech = Random("speech:" + key)
        if view["can_talk"] and seen["nearby"] and speech.random() < 0.18:
            intent.update(
                to=speech.choice(seen["nearby"]), say=f"我打算 {verb} {target}".strip()
            )
        return Reply(json.dumps(intent, ensure_ascii=False), tokens=0, attempts=1)

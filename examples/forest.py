"""Forest rules. No models, resident scheduling, conversation or research scoring."""

from __future__ import annotations

from random import Random
from typing import Any

Row = dict[str, Any]
ROAD = ("home", "west", "hill", "ford", "path", "east", "grove")
BANKS = ("west", "east")
CAPACITY = 5
BOX = 12
TIMBER = 4
ADULT = 8
HUNGRY = 6


def route(start: str, end: str, bridge: bool) -> list[str]:
    """Shortest path excluding the starting point."""

    def walk(a: str, b: str) -> list[str]:
        i, j = ROAD.index(a), ROAD.index(b)
        return list(ROAD[i + 1 : j + 1] if i < j else reversed(ROAD[j:i]))

    paths = [walk(start, end)]
    if bridge:
        for a, b in (BANKS, BANKS[::-1]):
            paths.append([*walk(start, a), b, *walk(b, end)])
    return min(paths, key=len)


class Forest:
    def __init__(self, seed: int = 42):
        self.seed = seed

    def initial(self, names: tuple[str, ...]) -> Row:
        rng = Random(f"{self.seed}:map")
        return {
            "seed": self.seed,
            "people": {
                n: {
                    "place": rng.choice(("home", "west", "east", "grove", "hill")),
                    "food": 1,
                    "wood": 0,
                    "hunger": rng.randrange(HUNGRY),
                }
                for n in names
            },
            "trees": {
                site: {
                    str(i): {"age": ADULT, "fruit": rng.randint(1, 3)} for i in range(6)
                }
                for site in ("west", "hill", "path", "east", "grove")
            },
            "box": {"food": 0, "wood": 0},
            "bridge": 0,
            "animals": ["west", "east"],
            "nature": [],
        }

    def observe(self, state: Row, name: str) -> Row:
        person = state["people"][name]
        here = person["place"]
        nearby = [
            n for n, p in state["people"].items() if n != name and p["place"] == here
        ]
        local = state["trees"].get(here, {})
        built = state["bridge"] >= TIMBER
        # Only local signposts disclose distances. A distant repair is not a public notice.
        distances = {
            dst: len(route(here, dst, built if here in BANKS else False))
            for dst in ROAD
            if dst != here
        }
        choices = {"go": list(distances)}
        view = {
            **person,
            "nearby": nearby,
            "trees": local,
            "distances": distances,
            "animals": state["animals"].count(here),
            "capacity": CAPACITY,
            "hungry_at": HUNGRY,
        }
        free = person["food"] + person["wood"] < CAPACITY
        if free:
            choices["pick"] = [k for k, t in local.items() if t["fruit"]]
            choices["chop"] = [k for k, t in local.items() if t["age"] >= ADULT]
        if person["food"]:
            choices["eat"] = [""]
            choices["give"] = nearby
            choices["plant"] = [k for k, t in local.items() if not t["age"]]
        if here in BANKS:
            view["bridge"] = [state["bridge"], TIMBER]
            if person["wood"] and not built:
                choices["build"] = ["bridge"]
        if here == "west":
            box = state["box"]
            view.update(box=box, box_capacity=BOX)
            if sum(box.values()) < BOX:
                choices["store"] = [k for k in box if person[k]]
            if free:
                choices["take"] = [k for k in box if box[k]]
        view["actions"] = {k: v for k, v in choices.items() if v}
        return view

    def _apply(self, state: Row, name: str, verb: str, target: str, built: bool) -> Row:
        people = state["people"]
        person = people[name]
        here = person["place"]
        box = state["box"]
        tree = state["trees"].get(here, {}).get(target)
        result: Row = {"ok": True, "reason": verb, "place": here}
        if verb == "go":
            path = route(here, target, built)
            person["place"] = path[0]
            result.update(arrived=path[0], done=len(path) == 1)
        elif verb in ("pick", "chop", "take"):
            if person["food"] + person["wood"] >= CAPACITY:
                return {"ok": False, "reason": "full"}
            if verb == "take":
                if not box[target]:
                    return {"ok": False, "reason": "box_empty"}
                box[target] -= 1
                person[target] += 1
            elif verb == "pick":
                if not tree or not tree["fruit"]:
                    return {"ok": False, "reason": "depleted"}
                tree["fruit"] -= 1
                person["food"] += 1
            else:
                if not tree or tree["age"] < ADULT:
                    return {"ok": False, "reason": "tree_gone"}
                tree.update(age=0, fruit=0)
                person["wood"] += 1
        elif verb == "plant":
            if not tree or tree["age"]:
                return {"ok": False, "reason": "occupied"}
            person["food"] -= 1
            tree["age"] = 1
        elif verb == "eat":
            person["food"] -= 1
            person["hunger"] = max(0, person["hunger"] - 6)
        elif verb == "give":
            recipient = people[target]
            if recipient["food"] + recipient["wood"] >= CAPACITY:
                return {"ok": False, "reason": "recipient_full"}
            person["food"] -= 1
            recipient["food"] += 1
        elif verb == "store":
            if sum(box.values()) >= BOX:
                return {"ok": False, "reason": "box_full"}
            person[target] -= 1
            box[target] += 1
        elif verb == "build":
            if state["bridge"] >= TIMBER:
                return {"ok": False, "reason": "already_built"}
            person["wood"] -= 1
            state["bridge"] += 1
            result["done"] = state["bridge"] == TIMBER
        else:
            raise ValueError("Unknown forest action")
        return result

    def advance(
        self, state: Row, step: int, actions: dict[str, tuple[str, str]]
    ) -> dict[str, Row]:
        people = state["people"]
        origin = {name: p["place"] for name, p in people.items()}
        results: dict[str, Row] = {}
        local: dict[str, list[Row]] = {}
        built = state["bridge"] >= TIMBER
        eligible = {
            name
            for name, (verb, target) in actions.items()
            if target in self.observe(state, name)["actions"].get(verb, ())
        }
        for name, (verb, target) in actions.items():
            if name not in eligible:
                results[name] = {"ok": False, "reason": "unavailable"}
                continue
            effect = self._apply(state, name, verb, target, built)
            results[name] = effect
            if effect["ok"]:
                local.setdefault(origin[name], []).append(
                    {"who": name, "action": verb, "target": target}
                )
        for name, person in people.items():
            feedback = results.setdefault(name, {})
            person["hunger"] += 1
            if person["hunger"] == HUNGRY:
                feedback["wake"] = True
            witnessed = [e for e in local.get(origin[name], ()) if e["who"] != name]
            if witnessed:
                feedback["witnessed"] = witnessed
                if any(
                    e["action"] == "give" and e["target"] == name for e in witnessed
                ):
                    feedback["wake"] = True
        self._nature(state, step)
        return results

    def _nature(self, state: Row, step: int) -> None:
        events: list[Row] = []
        state["nature"] = events
        for i, place in enumerate(state["animals"]):
            rng = Random(f"{self.seed}:animal:{step}:{i}")
            index = ROAD.index(place)
            site = rng.choice(ROAD[max(0, index - 1) : index + 2])
            state["animals"][i] = site
            fruit = [
                k for k, tree in state["trees"].get(site, {}).items() if tree["fruit"]
            ]
            if fruit:
                key = rng.choice(fruit)
                state["trees"][site][key]["fruit"] -= 1
                events.append({"animal": i, "ate": [site, key]})
        for trees in state["trees"].values():
            for tree in trees.values():
                if 0 < tree["age"] < ADULT:
                    tree["age"] += 1
                if tree["age"] == ADULT and step % 4 == 0:
                    tree["fruit"] = min(3, tree["fruit"] + 1)

"""Real named teams, with only model replies supplied offline."""

import asyncio
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

from examples.editorial import edit_notice
from examples.level import design_level
from tests.scenarios.offline_team import EditorialModel, LevelModel, ask, propose
from yawn_agent import (
    Agent,
    Budget,
    ModelError,
    Reply,
    Team,
    ToolContext,
    ToolOutput,
    Wait,
    WorkerPool,
    tool,
)


def requests(events):
    return [(e.member, e.target, e.status) for e in events if e.kind == "request"]


class Collaboration(unittest.IsolatedAsyncioTestCase):
    async def test_quote_changes_work_and_preserves_private_history(self):
        first = [("策划", "程序", "new"), ("策划", "试玩", "new")]
        revision = [("策划", "程序", "follow_up"), ("程序", "美术", "new")]
        for limit, asset, reuse, mode, days in (
            (5, "secret_id", 3, "定制", 5),
            (4, "secret_id", 3, "复用", 3),
            (4, "secret_id", 4, "复用", 4),
            (4, "", 3, "", 0),
            (2, "secret_id", 3, "", 0),
        ):
            with self.subTest(limit=limit, asset=asset, reuse=reuse):
                events = []
                model = AsyncMock(wraps=LevelModel())

                result = await design_level(
                    model, limit, asset=asset, reuse=reuse, on_event=events.append
                )
                seen = [call.args[0] for call in model.complete.await_args_list]
                self.assertEqual(result.committed, bool(mode))
                self.assertEqual(result.completed, bool(mode))
                if mode:
                    plan = result.require()
                    self.assertEqual(
                        (plan.mode, plan.days, plan.choice),
                        (mode, days, "必须在关闸和开炮之间选择"),
                    )
                else:
                    self.assertEqual((result.reason, result.value), ("blocked", None))
                    self.assertIn("超期" if asset else "缺少", result.text)
                self.assertEqual(
                    requests(events), first + (revision if limit < 5 else [])
                )
                calls = [(e.member, e.tool) for e in events if e.kind == "tool_done"]
                self.assertEqual(calls.count(("试玩", "check_power")), 1)
                self.assertEqual(calls.count(("美术", "find_asset")), int(limit < 5))
                self.assertEqual(
                    calls.count(("程序", "estimate")),
                    1 + int(limit < 5 and bool(asset)),
                )
                self.assertEqual(len({e.team_id for e in events}), 1)
                end = events[-1]
                self.assertEqual((end.kind, end.status), ("team_end", result.reason))
                self.assertEqual(
                    (end.step, end.tokens, end.calls),
                    (len(seen), len(seen), len(calls)),
                )
                starts = [e for e in events if e.kind == "start"]
                self.assertTrue(
                    all(
                        e.parent_id == result.run_id
                        for e in starts
                        if e.member in ("程序", "试玩")
                    )
                )
                for request in seen:
                    tools = {t.name for t in request.tools}
                    history = repr([m.text for m in request.messages])
                    if "find_asset" not in tools:
                        self.assertNotIn("secret_id", history)
                        self.assertNotIn("查资源库", history)
                    if tools & {"find_asset", "estimate", "check_power"}:
                        self.assertNotIn("开发上限", history)
                if limit < 5:
                    dev = [r for r in seen if "estimate" in {t.name for t in r.tools}]
                    self.assertIn(
                        "5", [m.text for m in dev[-1].messages if m.role == "tool"]
                    )
                    self.assertIn(
                        "必须在关闸",
                        next(m.text for m in seen[-1].messages if m.role == "tool"),
                    )
                    self.assertEqual(
                        next(e.parent_id for e in starts if e.member == "美术"),
                        [e.run_id for e in starts if e.member == "程序"][-1],
                    )

    async def test_members_overlap_and_single_slot_also_handles_nested_help(self):
        arrived = set()
        ready = asyncio.Event()

        class Rendezvous(LevelModel):
            async def complete(self, request):
                arrived.update(
                    {"estimate", "check_power"} & {t.name for t in request.tools}
                )
                if len(arrived) == 2:
                    ready.set()
                if arrived:
                    await ready.wait()
                return await super().complete(request)

        for width, model in ((2, Rendezvous()), (1, LevelModel())):
            pool = WorkerPool(lambda width=width: (width, 1), max_waiting=0)
            result = await asyncio.wait_for(design_level(model, 4, pool=pool), 2)
            self.assertEqual(result.require().mode, "复用")
            self.assertFalse(pool._active or pool._waiting)
        self.assertTrue(ready.is_set())

    async def test_unverified_reuse_never_passes(self):
        class Guess(LevelModel):
            async def complete(self, request):
                if request.messages[-1].role == "tool" and any(
                    "优先定制" in m.text for m in request.messages
                ):
                    return Reply(
                        '{"mode":"复用","days":3,"choice":"必须在关闸和开炮之间选择"}'
                    )
                return await super().complete(request)

        result = await design_level(Guess(), 4)
        self.assertEqual(
            (result.reason, result.committed, result.value), ("blocked", False, None)
        )
        self.assertIn("没有核实", result.text)

    async def test_rejection_does_not_enter_the_leader_history(self):
        class Check:
            def __bool__(self):
                return False

            def __call__(self, result):
                return "missing evidence"

        model = AsyncMock()
        model.complete.return_value = Reply("guess")
        lead = Agent(model, name="lead")
        thread = Team(members=[lead], leader=lead).session()
        result = await thread.run("review", check=Check())
        self.assertEqual((result.reason, result.text), ("blocked", "missing evidence"))
        self.assertFalse(result.committed or thread["lead"].messages)

    async def test_non_game_revisions(self):
        events = []
        result = await edit_notice(EditorialModel(), on_event=events.append)
        self.assertTrue(result.completed)
        self.assertIn("17:00", result.text)
        self.assertEqual(
            requests(events),
            [
                ("编辑", "作者", "new"),
                ("编辑", "作者", "follow_up"),
                ("作者", "资料员", "new"),
            ],
        )

    async def test_changing_recipients_private_models_and_no_implicit_memory(self):
        class Router:
            async def complete(self, request):
                last = request.messages[-1]
                if last.role == "tool":
                    return Reply(next(iter(json.loads(last.text).values())))
                return ask(**{last.text: "report"})

        private = AsyncMock()
        private.complete.return_value = Reply("east")
        other = AsyncMock()
        other.complete.return_value = Reply("west")
        lead = Agent(name="dispatch", instructions="private dispatch")
        east = Agent(private, name="甲", description="east desk")
        west = Agent(other, name="乙")
        team = Team(
            model=Router(),
            members=[west, lead, east],
            leader=lead,
            peers={lead.name: [west.name, east.name]},
        )
        one, two = await asyncio.gather(team.run("甲"), team.run("乙"))
        self.assertEqual((one.text, two.text), ("east", "west"))
        self.assertEqual(
            [m.text for m in private.complete.call_args.args[0].messages], ["report"]
        )
        thread = team.session()
        await thread.run("甲")
        await thread.run("甲")
        self.assertEqual(
            [m.text for m in private.complete.call_args.args[0].messages],
            ["report", "east", "report"],
        )
        self.assertEqual(len(thread["乙"].messages), 0)
        await team.run("甲")
        self.assertEqual(len(private.complete.call_args.args[0].messages), 1)
        renamed = replace(east, name="East desk")
        updated = Team(
            model=Router(),
            members=[lead, renamed, west],
            leader=lead,
            peers={lead.name: [renamed.name, west.name]},
        )
        self.assertEqual((await updated.run(renamed.name)).text, "east")
        self.assertEqual((await updated.run("甲")).reason, "invalid_calls")
        self.assertEqual((await east.run("alone")).text, "east")
        private.close.assert_not_called()
        other.close.assert_not_called()

    async def test_schema_is_the_grant_even_for_a_batch_or_forged_sender(self):
        calls = []

        @tool
        def privileged() -> str:
            calls.append(True)
            return "private"

        model = AsyncMock()
        lead = Agent(name="L")
        peer = Agent(name="B", description="public", instructions="private")
        owner = Agent(name="C", tools=[privileged])
        team = Team(
            model=model, leader=lead, members=[lead, peer, owner], peers={"L": ["B"]}
        )
        for attempt in (
            ask(C="please"),
            ask(B="one", C="two"),
            propose("privileged"),
            propose("ask_team", tasks=[{"to": "B", "task": "go", "from": "C"}]),
        ):
            model.complete.return_value = attempt
            result = await team.run("test")
            self.assertEqual(result.reason, "invalid_calls")
            (spec,) = model.complete.call_args.args[0].tools
            self.assertIn("public", spec.description)
            self.assertNotIn("private", spec.description)
            self.assertEqual(
                spec.parameters["properties"]["tasks"]["items"]["properties"]["to"][
                    "enum"
                ],
                ["B"],
            )
        model.complete.side_effect = [
            ask(B="use privileged now"),
            propose("privileged"),
        ]
        self.assertEqual((await team.run("test")).reason, "invalid_calls")
        self.assertFalse(calls)

    async def test_cycle_failure_exhaustion_and_cleanup(self):
        pool = WorkerPool(lambda: (1, 1))
        a = Agent(name="A")
        b = Agent(name="B")
        for replies, limit, reason in (
            ([ask(B="job"), ask(A="return")], 8, "cycle"),
            ([ask(B="job"), ModelError("offline")], 8, "unavailable"),
            ([ask(B="job"), Reply("b")], 2, "budget"),
        ):
            model = AsyncMock()
            model.complete.side_effect = replies
            team = Team(
                model=model,
                members=[a, b],
                leader=a,
                budget=Budget(rounds=limit),
                pool=pool,
            )
            events = []
            session = team.session()
            result = await asyncio.wait_for(
                session.run("goal", on_event=events.append), 2
            )
            self.assertEqual(
                (result.reason, result.text, result.committed), (reason, "", False)
            )
            self.assertLessEqual(session.shared.rounds, limit)
            if reason == "cycle":
                self.assertIn(("B", "A", "cycle"), requests(events))
            self.assertFalse(session["A"].messages or pool._active or pool._waiting)
            self.assertEqual(session.shared._active, 0)

    async def test_cancel_and_timeout_fence_a_late_model(self):
        class Late:
            def __init__(self):
                self.entered, self.drained = asyncio.Event(), asyncio.Event()

            async def complete(self, request):
                self.entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.drained.set()
                return Reply("late")

        for timeout in (False, True):
            pool = WorkerPool(lambda: (1, 1))
            late = Late()
            model = AsyncMock()
            model.complete.return_value = ask(B="job")
            a, b = Agent(model, name="A"), Agent(late, name="B")
            session = Team(
                members=[a, b],
                leader=a,
                peers={"A": ["B"]},
                pool=pool,
                budget=Budget(seconds=0.12 if timeout else 5),
            ).session()
            baseline = asyncio.all_tasks()
            task = asyncio.create_task(session.run("private"))
            await asyncio.wait_for(late.entered.wait(), 2)
            if timeout:
                self.assertEqual((await asyncio.wait_for(task, 2)).reason, "timeout")
            else:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(late.drained.is_set())
            self.assertFalse(pool._waiting or pool._active or session.shared._active)
            self.assertFalse(session["A"].messages or session["B"].messages)
            self.assertEqual(asyncio.all_tasks() - baseline, set())

    async def test_failed_peer_cannot_be_overridden_by_a_successful_sibling(self):
        model = AsyncMock()
        model.complete.side_effect = [ask(B="go", C="go"), Reply("fabricated success")]
        good, bad = AsyncMock(), AsyncMock()
        good.complete.return_value = Reply("ok")
        bad.complete.side_effect = ModelError("not available")
        a = Agent(model, name="A")
        result = await Team(
            members=[a, Agent(good, name="B"), Agent(bad, name="C")], leader=a
        ).run("go")
        self.assertEqual(
            (result.reason, result.text, model.complete.await_count),
            ("unavailable", "", 1),
        )

    async def test_unresolved_tool_failure_requires_the_matching_retry(self):
        calls = []

        @tool
        def lookup(key: str) -> str | ToolOutput:
            calls.append(key)
            if len(calls) == 1:
                return ToolOutput("offline", status="failed", retryable=True)
            return "verified"

        for retry in (None, "other", "same"):
            calls.clear()
            model = AsyncMock()
            replies = [ask(B="check"), propose("lookup", key="same")]
            if retry:
                replies.append(propose("lookup", key=retry))
            model.complete.side_effect = [*replies, Reply("done"), Reply("accepted")]
            lead, peer = Agent(name="A"), Agent(name="B", tools=[lookup])
            result = await Team(model=model, members=[lead, peer], leader=lead).run(
                "go"
            )
            self.assertEqual(
                result.reason, "stop" if retry == "same" else "tool_failed"
            )
            self.assertEqual(result.text, "accepted" if retry == "same" else "")

    async def test_member_approval_is_owned_by_its_real_session(self):
        effects = []

        @tool(confirm=lambda _: Wait("confirm", "Save?", "doc-v1"))
        def save() -> str:
            effects.append("saved")
            return "ok"

        model = AsyncMock()
        model.complete.side_effect = [
            ask(B="write"),
            propose("save"),
            Reply("verified"),
        ]
        lead, peer = Agent(name="A"), Agent(name="B", tools=[save])
        team = Team(model=model, members=[lead, peer], leader=lead, peers={"A": ["B"]})
        with self.assertRaises(ValueError):
            await team.run("go")
        session = team.session()
        result = await session.run("go")
        self.assertEqual(
            (result.reason, result.completed, result.waiting), ("waiting", False, ())
        )
        self.assertFalse(effects)
        self.assertEqual(session["B"].recovery, "resume")
        self.assertEqual(session.recovery, {"B": "resume"})
        with self.assertRaises(RuntimeError):
            await session.run("go")
        state = session["B"].checkpoint
        assert state is not None
        (pending,) = state.waiting
        resumed = await session["B"].resume({pending.id: True})
        self.assertEqual((resumed.writes[0].status, effects), ("success", ["saved"]))
        self.assertEqual(session["B"].recovery, "none")

    async def test_failure_during_nested_work_drains_and_does_not_hide_exceptions(self):
        entered = asyncio.Event()
        drained = asyncio.Event()
        pool = WorkerPool(lambda: (2, 2))

        class Broken:
            async def complete(self, request):
                await entered.wait()
                raise RuntimeError("model bug")

        class Slow:
            async def complete(self, request):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    drained.set()
                return Reply("late")

        model = AsyncMock()
        model.complete.return_value = ask(B="one", C="two")
        lead = Agent(model, name="A")
        team = Team(
            leader=lead,
            pool=pool,
            members=[lead, Agent(Broken(), name="B"), Agent(Slow(), name="C")],
        )
        session = team.session()
        with self.assertRaisesRegex(RuntimeError, "model bug"):
            await asyncio.wait_for(session.run("go"), 2)
        self.assertTrue(drained.is_set())
        self.assertFalse(session.shared._active or pool._active or pool._waiting)

    async def test_one_definition_two_simultaneous_grants_and_histories(self):
        @tool
        def east():
            return "east record"

        @tool
        def west():
            return "west record"

        class Router:
            async def complete(self, request):
                tools = {t.name: t for t in request.tools}
                last = request.messages[-1]
                await asyncio.sleep(0)
                if "ask_team" not in tools:
                    return Reply(last.text)
                allowed = tools.pop("ask_team").parameters["properties"]["tasks"]
                (target,) = allowed["items"]["properties"]["to"]["enum"]
                (self_name,) = tools
                if last.role == "user":
                    return propose(last.text)
                if last.text.endswith(" record"):
                    return ask(**{target: last.text})
                return Reply(json.loads(last.text)[target] + "/" + self_name)

        leader = Agent(Router(), name="L", tools=[east, west])
        members = [leader, Agent(name="A"), Agent(name="B")]

        def bind(target, name):
            edges, rights = {"L": [target]}, {"L": [name]}
            team = Team(
                members,
                leader=leader,
                model=leader.model,
                peers=edges,
                allowed_tools=rights,
            )
            edges["L"].clear()
            rights["L"].clear()
            return team.session()

        left, right = bind("A", "east"), bind("B", "west")
        first, second = await asyncio.gather(left.run("east"), right.run("west"))
        self.assertEqual(
            (first.text, second.text), ("east record/east", "west record/west")
        )
        self.assertNotEqual(left.shared.id, right.shared.id)
        self.assertFalse(left["B"].messages or right["A"].messages)
        self.assertEqual([m.text for m in left["A"].messages], ["east record"] * 2)
        self.assertEqual([m.text for m in right["B"].messages], ["west record"] * 2)
        self.assertEqual(
            [t.name for t in leader.session().turn().discover()], ["east", "west"]
        )
        self.assertEqual((await left.run("west")).reason, "invalid_calls")
        self.assertEqual((await right.run("east")).reason, "invalid_calls")
        self.assertFalse(left.recovery or right.recovery)

    def test_explicit_grants_reject_unknown_sources_and_targets(self):
        owner = Agent(AsyncMock(), name="owner")
        for options in (
            {"peers": {"unknown": []}},
            {"allowed_tools": {"owner": ["missing"]}},
            {"peers": {"owner": ["owner"]}},
        ):
            with self.assertRaises(ValueError):
                Team([owner], leader=owner, **options)
        with self.assertRaises(TypeError):
            Team([owner], leader=owner, peers={"owner": "other"})

    def test_malformed_rosters(self):
        a = Agent(name="A")
        for members, peers in (
            ([a, a], None),
            ([a, Agent()], None),
            ([a, Agent(name="B")], {"B": ["C"]}),
            ([Agent(name="A")], None),
        ):
            with self.assertRaises(ValueError):
                Team(model=AsyncMock(), members=members, leader=a, peers=peers)
        with self.assertRaises(ValueError):
            Team(members=[a], leader=a)
        with self.assertRaises(ValueError):
            a.session()


class DelegationBoundaries(unittest.IsolatedAsyncioTestCase):
    async def test_withdrawal_during_request_does_not_forward_the_task(self):
        for member, kind in (
            ("A", "request"),
            ("B", "start"),
            ("B", "context"),
            ("B", "model"),
        ):
            model = AsyncMock()
            model.complete.side_effect = [ask(B="private"), Reply("wrong recipient")]
            leader = Agent(name="A")
            peer = Agent(name="B")
            thread = Team(
                model=model, leader=leader, members=[leader, peer], peers={"A": ["B"]}
            ).session()

            def observe(event, kind=kind, member=member, thread=thread):
                if event.kind == kind and event.member == member:
                    thread["A"].clear()

            result = await thread.run("go", on_event=observe)
            self.assertEqual(result.reason, "revoked")
            self.assertEqual(model.complete.await_count, 1)
            self.assertFalse(thread["B"].messages)

    async def test_member_tool_failure_is_scoped_to_the_assignment(self):
        @tool
        def lookup(context: ToolContext, key: int = 1) -> ToolOutput:
            self.assertTrue(context.run_id)
            return ToolOutput("offline", status="failed", retryable=True)

        model = AsyncMock()
        model.complete.side_effect = [
            propose("lookup"),
            Reply("manual"),
            ask(B="task"),
            Reply("checked"),
            Reply("delivered"),
            ask(B="other"),
            propose("lookup"),
            Reply("fabricated"),
        ]
        leader = Agent(name="A")
        peer = Agent(name="B", tools=[lookup])
        thread = Team(
            model=model, leader=leader, members=[leader, peer], peers={"A": ["B"]}
        ).session()
        self.assertEqual((await thread["B"].run("manual")).text, "manual")
        self.assertEqual((await thread.run("go")).text, "delivered")
        accepted = thread["B"].messages.copy()
        self.assertEqual((await thread.run("again")).reason, "tool_failed")
        self.assertEqual(thread["B"].messages, accepted)

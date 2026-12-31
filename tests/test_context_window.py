import unittest
from unittest.mock import patch

from yawn_agent import Agent, ModelError, ReadCache, Reply, call_key, tool
from yawn_agent.context import (
    ContextOverflow,
    ContextWindow,
    _chars,
    compact_tools,
    retain_history,
)
from yawn_agent.model import Media, Message, ToolCall


def batch(*ids):
    return (
        Message(
            "assistant",
            "",
            calls=tuple(ToolCall(i, "read", "{}") for i in ids),
            continuation=object(),
        ),
        *(Message("tool", "result", call_id=i) for i in ids),
    )


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_seeded_index_does_not_restore_private_continuations(self):
        from yawn_agent import SessionState

        for cap in (100, None):
            session = SessionState(
                [Message("assistant", "old", continuation=object())], history_chars=cap
            )
            self.assertIsNone(session.messages[0].continuation)

    async def test_settled_batches_do_not_force_a_rescan_or_forget_current_reads(self):
        seen, calls = [], []

        @tool
        def read():
            calls.append(1)
            return "result"

        class Model:
            async def complete(self, request):
                seen.append(request.messages)
                if len(seen) <= 2:
                    return Reply(
                        tool_calls=(ToolCall("ab"[len(seen) - 1], "read", "{}"),)
                    )
                return Reply("ok")

        window = ContextWindow(100)
        session = Agent(Model(), [read], window=window).session(scope="s")
        session._commit([Message("developer", "fixed")])
        for i in range(400):
            session._commit(
                [Message("user", str(i)), *batch("a"), Message("assistant", "done")]
            )
        before = tuple(session.messages)
        run = session.turn()
        run.reads = ReadCache(call_key, lambda _: "duplicate")
        with patch("yawn_agent.context._chars", wraps=_chars) as count:
            result = await run.run("next")
        self.assertEqual((result.text, result.reused, calls), ("ok", 1, [1]))
        self.assertLess(count.call_count, 100)
        tail = session.messages[len(before) :]
        for rows, length in zip(seen, (1, 3, 5), strict=True):
            self.assertEqual(
                rows, window.fit((*before, *tail[:length]), protected_from=len(before))
            )

    async def test_evicted_call_before_checkpoint_cannot_invalidate_new_read(self):
        calls = []

        @tool
        def read():
            calls.append(1)
            return "result"

        class Model:
            step = 0

            async def complete(self, request):
                self.step += 1
                if self.step == 1:
                    first.steer(kind="pause")
                    return Reply("pause")
                if self.step < 4:
                    return Reply(
                        tool_calls=(ToolCall("ab"[self.step - 2], "read", "{}"),)
                    )
                return Reply("ok")

        session = Agent(Model(), [read], window=ContextWindow(64)).session()
        session.messages.extend(
            [Message("user", "x" * 80), *batch("a"), Message("assistant", "old")]
        )
        first = session.turn()
        self.assertEqual((await first.run("next")).reason, "paused")
        turn = session.turn()
        turn.reads = ReadCache(call_key, lambda _: "duplicate")
        result = await turn.resume()
        self.assertEqual((result.reason, result.reused, calls), ("stop", 1, [1]))

    async def test_indexed_clipping_keeps_the_same_turns_and_continuations_as_fit(self):
        session = Agent(OfflineStub(), window=ContextWindow(100)).session()
        session.retain_continuations = True
        session._commit([Message("system", "pin", continuation=object())])
        for i in range(4):
            session._commit(
                [
                    Message("user", ""),
                    Message("developer", str(i), continuation=object()),
                    Message("user", "file", (Media("file", "path"),)),
                    *batch("a", "b"),
                    Message("assistant", "end", continuation=object()),
                ]
            )
        history = session.messages
        for tool_chars in (2, 20, 1):
            for chars in (29, 47, 89, 300):
                for exchange in ((), batch("c"), batch("c", "d")[:2]):
                    window = ContextWindow(chars, tool_chars=tool_chars)
                    tail = (Message("user", "now"), *exchange)
                    rows = (*history, *tail)
                    try:
                        expected = window.fit(rows, protected_from=len(history))
                    except ContextOverflow:
                        with self.assertRaises(ContextOverflow):
                            window._select((), history, tail, None)
                        continue
                    actual, compressed = window._select((), history, tail, None)
                    self.assertEqual(compressed, expected is not rows)
                    self.assertEqual(actual, expected)
                    self.assertEqual(
                        [row.continuation for row in actual],
                        [row.continuation for row in expected],
                    )
                    session._commit([])

    async def test_retention_tracks_interleaved_pins_and_consecutive_users(self):
        session = Agent(OfflineStub(), window=ContextWindow(72)).session(
            history_chars=52
        )
        reference = []
        for i in range(20):
            rows = [
                Message("user", "first"),
                Message("developer", str(i)),
                Message("user", "second"),
                *(batch("a") if i % 2 else []),
                Message("assistant", "ok"),
            ]
            session._commit(rows)
            reference = retain_history([*reference, *rows], 52)
            self.assertEqual(session.messages, reference)

    async def test_retention_only_changes_successfully_committed_history(self):
        class Offline:
            async def complete(self, request):
                if request.messages[-1].text == "fail":
                    raise ModelError("offline")
                return Reply("ok")

        agent = Agent(Offline(), window=ContextWindow(16))
        full = agent.session()
        bounded = agent.session(history_chars=16)
        with self.assertRaises(ValueError):
            agent.session(history_chars=0)

        for session in (full, bounded):
            await session.run(Message("user", "1", (Media("image", "x" * 12),)))
            original = session.messages.copy()
            with self.assertRaises(ModelError):
                await session.run("fail")
            self.assertEqual(session.messages, original)
            await session.run("2")

        self.assertEqual(len(full.messages), 4)
        self.assertEqual(
            bounded.messages, [Message("user", "2"), Message("assistant", "ok")]
        )

    async def test_incremental_history_matches_reference_with_edits_and_tool_rounds(
        self,
    ):
        session = Agent(OfflineStub()).session(history_chars=37)
        expected = []
        for rows in (
            [Message("user", "notice")],
            [Message("user", "question"), Message("assistant", "ok")],
            [
                Message("user", "media", (Media("file", "path"),)),
                *batch("a"),
                Message("assistant", "yes"),
            ],
            [Message("user", ""), Message("assistant", "ok")],
            [Message("user", "large" * 10), Message("assistant", "ok")],
            [Message("user", "again"), Message("assistant", "ok")],
        ):
            session._commit(rows)
            expected = retain_history([*expected, *rows], 37)
            self.assertEqual(session.messages, expected)
            self.assertTrue(all(m.continuation is None for m in session.messages))
        session.messages[0] = Message("user", "changed" * 10)
        await session.run("new")
        self.assertEqual(
            session.messages, [Message("user", "new"), Message("assistant", "ok")]
        )
        session.clear()
        session.messages.extend(
            [
                Message("developer", "fixed"),
                Message("user", "old" * 40),
                Message("assistant", "before"),
            ]
        )
        await session.run("question")
        self.assertEqual(
            [m.text for m in session.messages], ["fixed", "question", "ok"]
        )

    async def test_index_matches_window_and_emits_compression_without_committing_private_rows(
        self,
    ):
        seen = []
        events = []

        class Model:
            async def complete(self, request):
                seen.append(request.messages)
                return Reply("ok")

        window = ContextWindow(31)
        agent = Agent(Model(), instructions="fixed", window=window)
        session = agent.session(history_chars=50, on_event=events.append, scope="A")
        for i in range(15):
            if i == 7:
                session = agent.session(
                    scope="A", snapshot=session.snapshot(), on_event=events.append
                )
            prompt = Message("user", str(i), (Media("image", "ref"),))
            extra = Message("user", "detail")
            rows = (Message("system", "fixed"), *session.messages, prompt, extra)
            expected = window.fit(rows, protected_from=len(rows) - 2)
            await session.run(prompt, context=[extra])
            self.assertEqual(seen[-1], expected)
            self.assertNotIn(extra, session.messages)
        self.assertIn("compressed", [e.kind for e in events])


class OfflineStub:
    async def complete(self, request):
        return Reply("ok")


class ContextTests(unittest.TestCase):
    def test_anchored_history_formats_only_the_visible_tail(self):
        from yawn_agent import anchored_window

        rows = [{"role": "user", "content": str(i)} for i in range(2000)]
        old = anchored_window(rows[:-1], budget=200, max_count=16)
        with patch(
            "yawn_agent.context.clip_message", side_effect=lambda text, *a, **k: text
        ) as clip:
            window = anchored_window(
                rows, budget=200, max_count=16, previous=old.anchor
            )
        self.assertEqual((window.reason, window.start), ("over_budget", 1991))
        self.assertEqual(window.messages, rows[1991:])
        self.assertLess(clip.call_count, 24)

    def test_native_compaction_invalidates_only_later_private_replay(self):
        class Assistant(dict):
            continuation = object()

        before = Assistant(role="assistant", content="read")
        result = {"role": "tool", "content": "original", "tool_call_id": "a"}
        after = Assistant(role="assistant", content="next")
        history = [before, result, after]
        forgotten = set()
        changed = compact_tools(
            history,
            budget=10,
            keep_recent=1,
            shorten=lambda _: "ref",
            on_compact=forgotten.update,
        )
        self.assertEqual((changed, forgotten), (1, {"a"}))
        self.assertIs(history[0], before)
        self.assertEqual(
            (result["content"], history[1]["content"]), ("original", "ref")
        )
        self.assertEqual(history[2], after)
        self.assertFalse(hasattr(history[2], "continuation"))
        self.assertIsNotNone(after.continuation)

    def test_retention_evicts_whole_turns_including_attachments_and_call_data(self):
        prefix = Message("system", "always keep")
        image = Media("image", "x" * 256)
        old = Message("user", "old", (image,))
        recent = [
            Message("user", "q"),
            *batch("a"),
            Message("assistant", "ok", continuation=object()),
        ]
        original = [prefix, old, Message("assistant", "yes"), *recent]
        # q + (a, read, {}) + (result, a) + ok
        kept = retain_history(original, 17)
        self.assertEqual(kept, [prefix, *recent])
        self.assertIs(kept[0], prefix)
        self.assertTrue(all(row.continuation is None for row in kept))
        self.assertIsNotNone(original[-1].continuation)
        self.assertEqual(retain_history(original, 16), [prefix])
        self.assertIs(retain_history(original, 300), original)

    def test_retention_preserves_unfinished_exchanges(self):
        pending = [Message("user", "u"), *batch("a", "b")[:2]]
        original = [Message("user", "old"), Message("assistant", "ok"), *pending]
        self.assertEqual(retain_history(original, 1), pending)

    def test_explicit_boundary_keeps_current_consecutive_inputs_together(self):
        history = (
            Message("user", "old" * 10),
            Message("user", "part 1"),
            Message("user", "part 2"),
        )
        self.assertEqual(ContextWindow(12).fit(history, protected_from=1), history[1:])
        with self.assertRaises(ContextOverflow):
            ContextWindow(11).fit(history, protected_from=1)

    def test_prefix_stays_stable_and_oldest_whole_turn_leaves_first(self):
        prefix = Message("system", "fixed")
        old = (Message("user", "long" * 12), *batch("a", "b"))
        recent = (
            Message("user", "more"),
            Message("assistant", "ok", continuation=object()),
        )
        current = (Message("user", "question"), Message("user", "details"))
        history = (prefix, *old, *recent, *current)
        self.assertIs(ContextWindow(200).fit(history, protected_from=7), history)
        kept = ContextWindow(35).fit(history, protected_from=7)
        self.assertEqual(kept, (prefix, *recent, *current))
        self.assertIs(kept[0], prefix)
        self.assertIsNone(kept[2].continuation)
        self.assertIsNotNone(recent[1].continuation)
        self.assertIs(ContextWindow(35).fit(kept, protected_from=3), kept)

    def test_older_tool_exchanges_can_leave_without_dropping_active_inputs(self):
        first = Message("user", "start")
        change = Message("user", "instead")
        latest = batch("c")
        messages = (first, *batch("a", "b"), change, *latest)
        result = ContextWindow(30).fit(messages, protected_from=0)
        self.assertEqual(result, (first, change, *latest))
        self.assertIsNone(result[2].continuation)
        self.assertIsNotNone(latest[0].continuation)

    def test_long_tool_results_have_strict_limits_and_keep_ids(self):
        prefix = (Message("user", "x"), *batch("a", "b")[:1])
        replies = (
            Message("tool", "0123456789", call_id="b"),
            Message("tool", "0123456789", call_id="a"),
        )
        result = ContextWindow(24, tool_chars=5).fit(
            (*prefix, *replies), protected_from=0
        )
        self.assertEqual([m.call_id for m in result[-2:]], ["b", "a"])
        self.assertEqual([len(m.text) for m in result[-2:]], [2, 5])
        self.assertTrue(result[-1].text.endswith("89"))
        self.assertIs(result[1], prefix[1])
        self.assertEqual(replies[0].text, "0123456789")

    def test_pending_exchange_cannot_be_evicted_or_partially_compacted(self):
        active = (Message("user", "x"), *batch("a", "b")[:2], Message("user", "new"))
        window = ContextWindow(32, tool_chars=2)
        self.assertEqual(window.fit(active, protected_from=3), active)
        with self.assertRaises(ContextOverflow):
            ContextWindow(18).fit(active, protected_from=3)
        with self.assertRaises(ContextOverflow):
            window.fit((*active[:3], active[2]), protected_from=3)

    def test_evicting_a_clipped_batch_counts_its_savings_only_once(self):
        history = (Message("user", "x"), *batch("a"), Message("user", "required"))
        with self.assertRaises(ContextOverflow):
            ContextWindow(7, tool_chars=1).fit(history, protected_from=3)
        self.assertEqual(
            ContextWindow(8, tool_chars=1).fit(history, protected_from=3), history[-1:]
        )

    def test_fixed_content_and_media_cannot_be_cut_to_fit(self):
        image = Media("image", "image-reference")
        messages = (Message("developer", "keep"), Message("user", "now", (image,)))
        with self.assertRaises(ContextOverflow):
            ContextWindow(20).fit(messages, protected_from=1)
        self.assertIs(ContextWindow(24).fit(messages, protected_from=1), messages)
        with self.assertRaises(ContextOverflow):
            ContextWindow(5).fit(messages, protected_from=len(messages))

    def test_summary_cannot_replace_instructions_or_see_private_continuations(self):
        seen = []

        def summarize(items):
            seen.extend(items)
            return "user agreed " * 20

        prefix = Message("system", "fixed")
        old = Message("user", "previous", (Media("file", "private" * 15),))
        current = Message("user", "new")
        history = (prefix, old, *batch("a"), current)
        result = ContextWindow(40, summarize=summarize).fit(history, protected_from=4)
        self.assertEqual((result[0], result[-1]), (prefix, current))
        self.assertEqual(result[1].role, "assistant")
        self.assertTrue(result[1].text.startswith("[history] "))
        self.assertLessEqual(sum(len(m.text) for m in result), 40)
        self.assertEqual([m.role for m in seen], ["user", "assistant", "tool"])
        self.assertTrue(all(not m.media and m.continuation is None for m in seen))

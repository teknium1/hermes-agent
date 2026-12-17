"""Replay protection across uncertain input, reconnects and later turns.

Review probes: an unconfirmed type was forgotten and retyped on unrelated
speech; stream retirement emptied the turn's edits; "again" anywhere in a
sentence exempted every old string; symbols were dropped when matching
dictation; unused fields or punctuation defeated same-turn duplicate checks.
"""

import asyncio as a
import io
import json
import time
import unittest

from apps.desktop.scripts import windwalker as W
from apps.desktop.scripts import windwalker_live as live
from tests.desktop.test_windwalker_turns import Gate


def call(cid, steps):
    return {"id": cid, "name": "desktop", "args": {"steps": steps}}


def text(s):
    return {"action": "type", "text": s}


def key(k):
    return {"action": "key", "key": k}


OLD = text("Reports")


class Desk(W.Session, Gate):
    """Session whose input thread marks dispatch like the real screen does."""

    def __init__(self, fail=None, during=None):
        super().__init__()
        self.fail, self.during, self.done = fail, during, []
        self.lock = a.Lock()
        self.recent = [object()]
        self.acted_at = 0.0

    def guard(self, epoch):
        if epoch != self.epoch:
            raise ValueError("Stopped")

    def validate(self, op):
        pass

    def screen_change(self, before, active=None):
        return "changed"

    def act(self, op, epoch):
        self.mark(epoch)  # input may now reach the desktop
        self.done.append(op)
        if self.during:
            self.during(self)
        if self.fail:
            reason, self.fail = self.fail, None
            raise ValueError(reason)


class Replay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        W.logfile = io.StringIO()
        W.SPEAK = False
        self._emit = W.emit
        W.emit = lambda *a_, **k: None

    def tearDown(self):
        W.emit = self._emit

    def delivered(self, words="Type Reports"):
        s = Desk()
        s.heard(words)
        s.sent = [W.action_identity(OLD)]
        s.used = True
        s.chain = dict(epoch=s.epoch, batches=1, fps=[json.dumps(s.sent, sort_keys=True)], at=time.monotonic())
        return s

    def later(self, s, words):
        s.new_turn()
        s.heard(words)
        return s

    async def test_unconfirmed_typing_is_not_retyped_by_unrelated_speech(self):
        s = Desk(fail="Typing not confirmed")
        s.heard("type coffee")
        r = await s.execute(call("one", [text("coffee")]))
        self.assertEqual(r["delivered"], 0)
        s.interrupt()
        s.heard("move left")
        self.assertEqual(s.requested_steps(call("two", [text("coffee")])), [])
        self.assertEqual(s.batch_refusal, "Earlier request")
        self.assertEqual(len(s.done), 1)

    async def test_completion_after_turn_change_is_remembered(self):
        s = Desk(during=lambda s: (s.new_turn(), s.heard("Scroll down")))
        s.heard("Type Reports")
        await s.execute(call("a", [OLD]))
        self.assertEqual(s.requested_steps(call("b", [OLD, key("return")])), [])

    async def test_pre_dispatch_refusal_is_not_remembered(self):
        class Miss(Desk):
            def act(self, op, epoch):
                raise ValueError("No window")

        s = Miss()
        s.heard("type coffee")
        await s.execute(call("one", [text("coffee")]))
        self.later(s, "type coffee in the notes")
        self.assertTrue(s.requested_steps(call("two", [text("coffee")])))
        self.assertNotIn("coffee", s.prior_typed)

    def test_retirement_keeps_edits(self):
        s = self.delivered()
        live.retire(s)
        s.await_speech = False
        s.heard("Scroll down")
        self.assertEqual(s.requested_steps(call("b", [OLD, key("return")])), [])

    def test_history_survives_many_later_edits(self):
        s = self.delivered()
        s.new_turn()
        s.sent = [text(str(k)) for k in range(40)]
        self.later(s, "Scroll down")
        self.assertEqual(s.requested_steps(call("b", [OLD])), [])

    def test_again_on_other_work_is_not_a_retype(self):
        s = self.later(self.delivered(), "Save the file again.")
        self.assertEqual(s.requested_steps(call("b", [OLD, key("ctrl+s")])), [])

    def test_do_that_again_only_repeats_the_last_edit(self):
        s = self.delivered()
        s.new_turn()
        s.sent = [text("Final")]
        self.later(s, "Do that again")
        self.assertEqual(s.requested_steps(call("b", [OLD])), [])
        s2 = self.delivered()
        s2.new_turn()
        s2.sent = [text("Final")]
        self.later(s2, "Do that again")
        self.assertTrue(s2.requested_steps(call("c", [text("Final")])))

    def test_negated_mention_is_not_consent(self):
        s = self.later(self.delivered(), "Scroll down without typing Reports")
        self.assertEqual(s.requested_steps(call("b", [OLD])), [])
        s = self.later(self.delivered(), "don't type Reports, scroll down")
        self.assertEqual(s.requested_steps(call("b", [OLD])), [])

    def test_symbols_in_earlier_text_matter(self):
        s = Desk()
        for prior, spoken, new, allow in [
            ("C++", "Type C instead", "C++", False),
            ("9.99", "Type 9-99", "9.99", False),
            ("art", "type cart", "art", False),
            ("🌐", "Type 🌐", "🌐", True),
            ("你好", "请输入你好", "你好", True),
            ("red blue", "type red, blue", "red blue", True),
            ("Hello, world!", "type hello world in the subject line", "Hello, world!", True),
            ("C++", "type C++ in the box", "C++", True),
            ("9.99", "type 9.99", "9.99", True),
        ]:
            with self.subTest(spoken=spoken):
                s.prior_typed = [W._words(prior)]
                s.turn_text = spoken
                s.used = False
                self.assertEqual(bool(s.requested_steps(call("a", [text(new)]))), allow)

    def test_same_edit_with_extra_field_or_punctuation_is_a_duplicate(self):
        for op in (dict(OLD, x=10), text("Reports."), text(" reports ")):
            with self.subTest(op=op):
                s = self.delivered()
                self.assertEqual(s.requested_steps(call("b", [op])), [])
                self.assertEqual(s.batch_refusal, "Already done")

    def test_different_edits_and_explicit_repetition_still_work(self):
        s = self.delivered()
        self.assertTrue(s.requested_steps(call("b", [text("Reports 2")])))
        self.assertTrue(s.requested_steps(call("c", [{"action": "click", "x": 10, "y": 20}])))
        for words in ("type Reports again", "Do that again", "repeat that", "type it once more", "add Reports here too"):
            with self.subTest(words=words):
                s = self.later(self.delivered(), words)
                self.assertEqual(s.requested_steps(call("b", [OLD])), [OLD])


if __name__ == "__main__":
    unittest.main()

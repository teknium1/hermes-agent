"""False replay refusals on corrections and repeated navigation.

Trace pattern: a click on 'Twitter tab' (390, 14) is delivered; the user
speaks again; the model sends the same click 8 s later under a new call id and
it was refused as "Replayed batch" ("Those steps were already done"); the
model's corrected click (235, 14) was then refused as "Replay blocked". New
speech authorizes repeating a pointer action, and a refusal that sent nothing
must leave room for one corrected batch. Typing and submitting keys stay
protected against resends.
"""

import io
import time
import unittest

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_replay import Desk, call, key, text


def click(x, y, target="Twitter tab"):
    return {"action": "click", "x": x, "y": y, "target": target}


class Clicker(Desk):
    async def refresh_target(self, op, epoch):
        self.guard(epoch)


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        W.logfile = io.StringIO()
        W.SPEAK = False
        self._emit = W.emit
        W.emit = lambda *a_, **k: None

    def tearDown(self):
        W.emit = self._emit

    def speak(self, s, words):
        s.new_turn()
        s.heard(words)
        s.heard_at = time.monotonic() - 0.5

    async def test_same_click_after_new_speech_is_delivered(self):
        s = Clicker()
        self.speak(s, "switch to the Twitter tab")
        r1 = await s.execute(call("a", [click(390, 14)]))
        self.assertEqual(r1["delivered"], 1)
        self.speak(s, "no, the Twitter tab")
        r2 = await s.execute(call("b", [click(390, 14)]))
        self.assertEqual(r2["delivered"], 1, r2)
        s.frame += 1  # the post-click screen arrives
        r3 = await s.execute(call("c", [click(235, 14)]))
        self.assertEqual(r3["delivered"], 1, r3)
        self.assertEqual([(op["x"], op["y"]) for op in s.done], [(390, 14), (390, 14), (235, 14)])

    async def test_pre_input_refusal_leaves_one_correction(self):
        class Moved(Clicker):
            moves = 1

            async def refresh_target(self, op, epoch):
                if self.moves:
                    self.moves -= 1
                    raise ValueError("Target changed")

        s = Moved()
        self.speak(s, "open the Twitter tab")
        r1 = await s.execute(call("a", [click(390, 14)]))
        self.assertEqual(r1["delivered"], 0)
        self.assertNotIn("Do not retry", r1["error"])
        r2 = await s.execute(call("b", [click(235, 14)]))
        self.assertEqual(r2["delivered"], 1, r2)
        self.assertEqual(len(s.done), 1)

    async def test_typing_and_submit_are_not_resent_on_new_speech(self):
        s = Clicker()
        self.speak(s, "type hello and press enter")
        r1 = await s.execute(call("a", [text("hello"), key("return")]))
        self.assertEqual(r1["delivered"], 2)
        self.speak(s, "did it work")
        r2 = await s.execute(call("b", [text("hello"), key("return")]))
        self.assertEqual(r2["delivered"], 0)
        self.assertEqual(len(s.done), 2)

    async def test_refused_replay_does_not_block_the_correction(self):
        s = Clicker()
        self.speak(s, "type hello and press enter")
        await s.execute(call("a", [text("hello"), key("return")]))
        self.speak(s, "type hello and press enter, then click the Twitter tab")
        r2 = await s.execute(call("b", [text("hello"), key("return")]))
        self.assertEqual(r2["delivered"], 0)
        self.assertNotIn("Do not retry", r2["error"])
        r3 = await s.execute(call("c", [click(235, 14)]))
        self.assertEqual(r3["delivered"], 1, r3)
        self.assertEqual(len(s.done), 3)

    def test_referenced_last_query_can_be_entered_again(self):
        # Repeated search elsewhere and moving misplaced text are requests
        # for the previous request's text, named by reference.
        for words in ("search that on the other site", "no, put it in the search box",
                      "type it into the search field instead", "look the same thing up there"):
            with self.subTest(words=words):
                s = Desk()
                s.heard("search for blue whales")
                s.sent = [W.action_identity(text("blue whales"))]
                s.new_turn()
                s.heard(words)
                self.assertTrue(s.requested_steps(call("b", [text("blue whales")])), s.batch_refusal)

    def test_unreferenced_or_older_text_stays_blocked(self):
        for words, typed in (("close that window", "blue whales"), ("scroll down", "blue whales"),
                             ("don't type that, scroll down", "blue whales"),
                             ("search that again", "older query")):
            with self.subTest(words=words, typed=typed):
                s = Desk()
                s.prior_typed = [W._words("older query")]
                s.heard("search for blue whales")
                s.sent = [W.action_identity(text("blue whales"))]
                s.new_turn()
                s.heard(words)
                self.assertEqual(s.requested_steps(call("b", [text(typed)])), [])
                self.assertEqual(s.batch_refusal, "Earlier request")

    def test_refusal_text_never_claims_success(self):
        for reason in ("Replayed batch", "Already done", "Replay blocked"):
            with self.subTest(reason=reason):
                s = Desk()
                s.batch_refusal = reason
                r = W.refusal(reason) if reason == "Replayed batch" else s.rejected_steps(True)
                blob = " ".join(str(v) for v in r.values()).lower()
                self.assertNotIn("steps were already done", blob)
                self.assertNotIn("finished", blob)


if __name__ == "__main__":
    unittest.main()

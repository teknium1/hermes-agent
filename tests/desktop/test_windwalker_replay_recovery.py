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
        from apps.desktop.scripts.windwalker_tabs import SelectedTabWindow

        class Verified(Clicker):
            async def step(self, op, epoch):
                await super().step(op, epoch)
                return SelectedTabWindow(10)

        s = Verified()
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

    def test_reference_to_another_object_does_not_reuse_text(self):
        # "that window" / "this tab" name a different thing, not the earlier text,
        # including text whose delivery was only attempted.
        for words in ("move that window left", "use this tab instead", "find that button",
                      "put that file in the archive", "type into this field"):
            for delivered in (True, False):
                with self.subTest(words=words, delivered=delivered):
                    s = Desk()
                    s.heard("type blue whales")
                    if delivered:
                        s.sent = [W.action_identity(text("blue whales")), W.action_identity(key("return"))]
                    else:
                        s.attempted = ["blue whales"]
                    s.new_turn()
                    s.heard(words)
                    self.assertEqual(s.requested_steps(call("b", [text("blue whales")])), [])
                    self.assertEqual(s.batch_refusal, "Earlier request")

    def test_reuse_expires_after_unrelated_input_turn(self):
        s = Desk()
        s.heard("type blue whales")
        s.sent = [W.action_identity(text("blue whales"))]
        s.new_turn()
        s.heard("move right")
        s.sent = [W.action_identity(key("right"))]
        s.new_turn()
        s.heard("search that on the other site")
        self.assertEqual(s.requested_steps(call("b", [text("blue whales")])), [])
        self.assertEqual(s.batch_refusal, "Earlier request")
        self.assertIn("blue whales", s.prior_typed)
        # Dictation still names the text explicitly.
        s.new_turn()
        s.heard("type blue whales in the other box")
        self.assertTrue(s.requested_steps(call("c", [text("blue whales")])), s.batch_refusal)

    def test_reference_survives_a_turn_that_sent_nothing(self):
        s = Desk()
        s.heard("search for blue whales")
        s.sent = [W.action_identity(text("blue whales"))]
        s.new_turn()
        s.heard("what does it say")
        s.new_turn()
        s.heard("search that on the other site")
        self.assertTrue(s.requested_steps(call("b", [text("blue whales")])), s.batch_refusal)

    def test_redirection_with_text_nouns_and_places(self):
        for words in ("put that text in the title", "paste it here", "type that again please",
                      "use the same query on the next site", "enter it into the address bar",
                      "write that down in the notes", "add this to the end"):
            with self.subTest(words=words):
                s = Desk()
                s.heard("search for blue whales")
                s.sent = [W.action_identity(text("blue whales"))]
                s.new_turn()
                s.heard(words)
                self.assertTrue(s.requested_steps(call("b", [text("blue whales")])), s.batch_refusal)

    def test_context_remark_does_not_authorize_old_search(self):
        # Trace: "Okay, we are on Discord now." many turns after a search; the
        # model proposed click, the old query, Return. Nothing names the text.
        hud = []
        W.emit = lambda kind, text: hud.append((kind, text))
        s = Desk()
        s.heard("search for synthetic query words")
        s.sent = [W.action_identity(click(10, 10)), W.action_identity(text("synthetic query words")),
                  W.action_identity(key("return"))]
        for k in range(22):
            s.new_turn()
            s.heard(f"scroll down {k}")
            s.sent = [W.action_identity(key("down"))]
        s.new_turn()
        s.heard("Okay, we are on Discord now.")
        steps = [click(200, 300, "Message box"), text("synthetic query words"), key("return")]
        for _ in range(2):
            self.assertEqual(s.requested_steps(call("b", steps)), [])
            self.assertEqual(s.batch_refusal, "Earlier request")
        # One short clarification on the HUD per request, never the text itself.
        notes = [v for k, v in hud if k == "action"]
        self.assertEqual(len(notes), 1, hud)
        self.assertNotIn("synthetic", notes[0].casefold())
        self.assertNotIn("query", notes[0].casefold())
        self.assertIn("ask", W.FOLLOWUP_HINTS["Earlier request"].casefold())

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

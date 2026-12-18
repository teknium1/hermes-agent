"""Cross-turn replay needs repeat intent; refused input is not "already sent".

Review probes (r-proof, r-tabs): after any new speech the same Ctrl+W, Alt+F4,
"Close Inbox tab" click, checkbox click or printable key was dispatched again
on "did it work"; a batch whose first click landed before focus moved replayed
that click on the next turn; a call queued before a "Replayed batch" refusal
re-sent Return as the "correction"; and a click refused before dispatch was
later reported as "already sent". Switching to a named tab again and explicit
"again" must keep working.
"""

import io
import time
import unittest

from apps.desktop.scripts import windwalker as W
from apps.desktop.scripts import windwalker_intent as I
from tests.desktop.test_windwalker_replay import call, key, text
from tests.desktop.test_windwalker_replay_recovery import Clicker, click


class Base(unittest.IsolatedAsyncioTestCase):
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


class ConsequentialRepeat(Base):
    async def test_close_is_not_replayed_on_unrelated_speech(self):
        for op in (key("ctrl+w"), key("alt+f4"), click(185, 14, "Close Inbox tab"), key("return")):
            with self.subTest(op=op):
                s = Clicker()
                self.speak(s, "close the Inbox tab")
                self.assertEqual((await s.execute(call("a", [dict(op)])))["delivered"], 1)
                self.speak(s, "did it work")
                r = await s.execute(call("b", [dict(op)]))
                self.assertEqual(r["delivered"], 0, r)
                self.assertNotIn("already sent", str(r))
                self.assertEqual(len(s.done), 1)

    async def test_toggle_click_and_printable_key_need_repeat_intent(self):
        for first, words, op in (("click the checkbox", "why did you do that", click(400, 250, "Toolbar")),
                                 ("press the letter a", "did it work", key("a"))):
            with self.subTest(op=op):
                s = Clicker()
                self.speak(s, first)
                await s.execute(call("a", [dict(op)]))
                self.speak(s, words)
                r = await s.execute(call("b", [dict(op)]))
                self.assertEqual(r["delivered"], 0, r)
                self.assertEqual(len(s.done), 1)

    async def test_fresh_pointer_instruction_retries_only_the_requested_pointer_input(self):
        target = click(440, 227, "Copy")
        for words, expected in (("Dude, click it.", 1), ("Click Copy.", 1), ("why didn't you click it?", 0),
                                ("don't click it", 0), ("click Cancel", 0)):
            s = Clicker()
            self.speak(s, "copy the selection")
            await s.execute(call("a", [dict(target)]))
            self.speak(s, words)
            result = await s.execute(call("b", [dict(target)]))
            self.assertEqual(result["delivered"], expected, words)

    async def test_explicit_repeat_still_works(self):
        for first, words, op in (("press enter", "press enter again", key("return")),
                                 ("close this tab", "do that again", key("ctrl+w")),
                                 ("click the checkbox", "click it once more", click(400, 250, "Checkbox"))):
            with self.subTest(words=words):
                s = Clicker()
                self.speak(s, first)
                await s.execute(call("a", [dict(op)]))
                self.speak(s, words)
                r = await s.execute(call("b", [dict(op)]))
                self.assertEqual(r["delivered"], 1, r)
                self.assertEqual(len(s.done), 2)

    async def test_negated_or_questioned_repeat_is_not_intent(self):
        for words in ("don't do that again", "did you press enter again?", "why did it close again"):
            with self.subTest(words=words):
                s = Clicker()
                self.speak(s, "press enter")
                await s.execute(call("a", [key("return")]))
                self.speak(s, words)
                r = await s.execute(call("b", [key("return")]))
                self.assertEqual(r["delivered"], 0, r)

    async def test_unverified_point_cannot_be_replayed_by_labeling_it_a_tab(self):
        s = Clicker()
        self.speak(s, "switch to the Twitter tab")
        await s.execute(call("a", [click(600, 300)]))
        self.speak(s, "did it work")
        r = await s.execute(call("b", [click(600, 300)]))
        self.assertEqual(r["delivered"], 0, r)

    async def test_named_tab_switch_is_a_correction(self):
        # Exact user repro and a re-check: re-selecting a named tab is navigation.
        for words in ("no, the Twitter tab", "did it work"):
            with self.subTest(words=words):
                from apps.desktop.scripts.windwalker_tabs import SelectedTabWindow
                s = Clicker()
                async def verified(op, epoch):
                    return SelectedTabWindow(10)
                s.step = verified
                self.speak(s, "switch to the Twitter tab")
                await s.execute(call("a", [click(390, 14)]))
                self.speak(s, words)
                r = await s.execute(call("b", [click(390, 14)]))
                self.assertEqual(r["delivered"], 1, r)

    async def test_old_input_outside_the_window_is_not_a_replay(self):
        s = Clicker()
        self.speak(s, "click the checkbox")
        await s.execute(call("a", [click(400, 250, "Toolbar")]))
        s.sent_input.items = [(fp, at - 60, epoch) for fp, at, epoch in s.sent_input.items]
        self.speak(s, "click the checkbox")
        self.assertEqual((await s.execute(call("b", [click(400, 250, "Toolbar")])))["delivered"], 1)


class PartialPrefix(Base):
    async def test_delivered_prefix_is_not_resent_next_turn(self):
        class Lost(Clicker):
            async def refresh_target(self, op, epoch):
                if op["x"] == 480 and getattr(self, "lose", True):
                    self.lose = False
                    raise ValueError("Focus changed")

        s = Lost()
        a, b = click(500, 500, "Toolbar"), click(480, 500, "Toolbar")
        self.speak(s, "click the checkbox then the toolbar")
        r1 = await s.execute(call("a", [dict(a), dict(b)]))
        self.assertEqual(r1["delivered"], 1)
        self.speak(s, "did that work")
        r2 = await s.execute(call("b", [dict(a), dict(b)]))
        self.assertEqual(r2["delivered"], 0, r2)
        # The disjoint remainder is still a valid re-aim.
        r3 = await s.execute(call("c", [dict(b)]))
        self.assertEqual(r3["delivered"], 1, r3)
        self.assertEqual([op["x"] for op in s.done], [500, 480])


class QueuedResubmit(Base):
    async def drain(self, s):
        out = []
        while not s.queue.empty():
            c = s.queue.get_nowait()
            out.append(await s.execute(c))
        return out

    async def refused_return(self):
        s = Clicker()
        self.speak(s, "press enter")
        await s.execute(call("a", [key("return")]))
        self.speak(s, "did that work")
        return s

    async def test_call_queued_before_refusal_is_not_a_correction(self):
        s = await self.refused_return()
        await s.enqueue_calls({"functionCalls": [call("b", [key("return")]),
                                                 call("c", [key("return"), key("right")])]})
        r1, r2 = await self.drain(s)
        self.assertEqual(r1["delivered"], 0)
        self.assertEqual(r2["delivered"], 0, r2)
        self.assertEqual(r2["outcome"], "not_attempted")
        self.assertEqual([op["key"] for op in s.done], ["return"])
        # The stale call did not use up the correction: a disjoint re-aim runs.
        await s.enqueue_calls({"functionCalls": [call("d", [key("right")])]})
        (r3,) = await self.drain(s)
        self.assertEqual(r3["delivered"], 1, r3)
        self.assertEqual([op["key"] for op in s.done], ["return", "right"])

    async def test_correction_may_not_resend_the_refused_input(self):
        s = await self.refused_return()
        await s.enqueue_calls({"functionCalls": [call("b", [key("return")])]})
        await self.drain(s)
        await s.enqueue_calls({"functionCalls": [call("c", [key("return"), key("right")])]})
        (r,) = await self.drain(s)
        self.assertEqual(r["delivered"], 0, r)
        self.assertEqual([op["key"] for op in s.done], ["return"])


class RefusedIsNotSent(Base):
    async def test_unsent_click_is_never_called_already_sent(self):
        class Moved(Clicker):
            async def refresh_target(self, op, epoch):
                if getattr(self, "moves", 2):
                    self.moves = getattr(self, "moves", 2) - 1
                    raise ValueError("Focus changed")

        s = Moved()
        self.speak(s, "click the toolbar")
        r1 = await s.execute(call("a", [click(500, 500, "Toolbar")]))
        self.assertEqual((r1["delivered"], r1["attempted"]), (0, 0))
        r2 = await s.execute(call("b", [click(500, 500, "Toolbar")]))
        self.assertEqual(r2["delivered"], 0)
        self.assertEqual(r2["outcome"], "not_attempted", r2)
        self.assertNotIn("duplicate", r2)
        self.assertNotIn("already sent", str(r2))
        self.assertEqual(s.done, [])

    async def test_same_point_with_new_tab_name_is_a_correction(self):
        class Miss(Clicker):
            def act(self, op, epoch):
                if op["target"] == "Twitter tab":
                    raise ValueError("Tab not found")
                super().act(op, epoch)

        s = Miss()
        self.speak(s, "go to Twitter tab")
        r1 = await s.execute(call("a", [click(185, 14, "Twitter tab")]))
        self.assertEqual(r1["delivered"], 0)
        r2 = await s.execute(call("b", [click(185, 14, "Home / X tab")]))
        self.assertEqual(r2["delivered"], 1, r2)

    def test_delivered_click_is_still_a_same_turn_duplicate(self):
        # Target text alone never turns sent input into new input.
        self.assertEqual(I.action_identity(click(1, 2, "A tab")), I.action_identity(click(1, 2, "B tab")))


if __name__ == "__main__":
    unittest.main()

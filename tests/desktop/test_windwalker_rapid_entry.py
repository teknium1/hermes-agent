"""Two distinct text entries inside the replay window are not a replay.

Repro (sky6): "search for cats" then "search for dogs" within 10 s sent
Ctrl+L / text / Return twice; the second batch was refused as "Replayed batch"
because Ctrl+L and Return matched the first. Same for dictation framed by
Ctrl+A / Ctrl+S, and for "search that on the other site", which re-enters the
last text on purpose. Unrelated clicks and keys, and a resent identical entry,
must still be refused.
"""

import io
import time
import unittest

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_replay import call, key, text
from tests.desktop.test_windwalker_replay_recovery import Clicker, click


def search(q):
    return [key("ctrl+l"), text(q), key("return")]


def dictate(q):
    return [key("ctrl+a"), text(q), key("ctrl+s")]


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

    async def run_two(self, first, a, second, b):
        s = Clicker()
        self.speak(s, first)
        r1 = await s.execute(call("a", a))
        self.assertEqual(r1["delivered"], len(a), r1)
        self.speak(s, second)
        return s, await s.execute(call("b", b))


class DistinctEntries(Base):
    async def test_second_search_shares_ctrl_l_and_return(self):
        s, r = await self.run_two("search for cats", search("cats"), "search for dogs", search("dogs"))
        self.assertEqual(r["delivered"], 3, r)
        self.assertEqual([op.get("text") or op["key"] for op in s.done],
                         ["ctrl+l", "cats", "return", "ctrl+l", "dogs", "return"])

    async def test_second_dictation_shares_ctrl_a_and_ctrl_s(self):
        s, r = await self.run_two("type hello world and save", dictate("hello world"),
                                  "type goodbye moon and save", dictate("goodbye moon"))
        self.assertEqual(r["delivered"], 3, r)
        self.assertEqual(len(s.done), 6)

    async def test_entry_split_across_calls_in_one_turn(self):
        s = Clicker()
        self.speak(s, "search for cats")
        await s.execute(call("a", search("cats")))
        self.speak(s, "search for dogs")
        r1 = await s.execute(call("b", [key("ctrl+l"), text("dogs")]))
        s.frame += 1  # the follow-up waits for a post-input frame
        r2 = await s.execute(call("c", [key("return")]))
        self.assertEqual((r1["delivered"], r2["delivered"]), (2, 1), (r1, r2))

    async def test_search_that_on_the_other_site(self):
        s, r = await self.run_two("search for cats", search("cats"), "search that on the other site",
                                  [click(390, 14, "Bing tab")] + search("cats"))
        self.assertEqual(r["delivered"], 4, r)
        self.assertEqual(sum(op.get("text") == "cats" for op in s.done), 2)


class StillRefused(Base):
    async def test_identical_entry_on_unrelated_speech(self):
        for words in ("did it work", "why did you do that"):
            with self.subTest(words=words):
                s, r = await self.run_two("search for cats", search("cats"), words, search("cats"))
                self.assertEqual(r["delivered"], 0, r)
                self.assertEqual(len(s.done), 3)

    async def test_question_about_the_last_entry(self):
        for words in ("did you search that?", "did it type that"):
            with self.subTest(words=words):
                s, r = await self.run_two("search for cats", search("cats"), words, search("cats"))
                self.assertEqual(r["delivered"], 0, r)
                self.assertEqual(len(s.done), 3)

    async def test_bare_submit_after_new_speech(self):
        s, r = await self.run_two("search for cats", search("cats"), "did that work", [key("return")])
        self.assertEqual(r["delivered"], 0, r)
        self.assertEqual(len(s.done), 3)

    async def test_new_text_does_not_carry_an_earlier_click(self):
        s = Clicker()
        self.speak(s, "click the checkbox")
        await s.execute(call("a", [click(400, 250, "Toolbar")]))
        self.speak(s, "search for dogs")
        r = await s.execute(call("b", [click(400, 250, "Toolbar")] + search("dogs")))
        self.assertEqual(r["delivered"], 0, r)
        self.assertEqual(len(s.done), 1)

    async def test_later_text_cannot_authorize_resubmitting_before_typing(self):
        s, r = await self.run_two("search for cats", search("cats"), "search for dogs",
                                  [key("return"), text("dogs")])
        self.assertEqual(r["delivered"], 0, r)
        self.assertEqual(len(s.done), 3)

    async def test_new_text_does_not_carry_a_close_chord(self):
        s = Clicker()
        self.speak(s, "close the tab")
        await s.execute(call("a", [key("ctrl+w")]))
        self.speak(s, "search for dogs")
        r = await s.execute(call("b", [key("ctrl+w")] + search("dogs")))
        self.assertEqual(r["delivered"], 0, r)

    async def test_reuse_does_not_carry_an_earlier_click(self):
        s = Clicker()
        self.speak(s, "click the checkbox then search for cats")
        await s.execute(call("a", [click(400, 250, "Toolbar")] + search("cats")))
        self.speak(s, "search that on the other site")
        r = await s.execute(call("b", [click(400, 250, "Toolbar")] + search("cats")))
        self.assertEqual(r["delivered"], 0, r)


if __name__ == "__main__":
    unittest.main()

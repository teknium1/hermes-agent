"""Speech-settled timing: act fast when it is safe, wait only when it is not.

The speech gate (test_windwalker_speech_gate) holds a first batch until the
microphone is quiet and refuses a plan the user kept talking past. Measured
costs of that rule on the worker:

- A plan whose transcript already names a reversible navigation ("open the
  file manager") waited out the user's trailing words and was then refused,
  so even the obvious first step cost a full re-plan.
- A refusal waited for the user to finish. Live stops transcribing while a
  tool call is unresolved (wwswarm3/livewire), so holding the call while the
  user talks loses the very words the re-plan needs.
- Keep user corrections during playback eligible to interrupt a pending action.

Typing and other edits still wait for settled speech, and a follow-up planned
before the user finished (or before a redirect was heard) never runs.
"""

import asyncio as a
import io
import time
import unittest

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_correction import Desk, call
from tests.desktop.test_windwalker_speech_gate import LOUD, QUIET

OPEN = [{"action": "open_app", "text": "file manager"}]
SCROLL = [{"action": "scroll", "direction": "down"}]
TYPE = [{"action": "type", "text": "Reports"}]
KEY = [{"action": "key", "key": "ctrl+shift+n"}]


class SpeechSettled(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        W.logfile = io.StringIO()
        self._emit, W.emit = W.emit, lambda *_: None

    def tearDown(self):
        W.emit = self._emit

    def session(self, text):
        s = Desk(None)
        s.lock = a.Lock()
        s.recent = [object()]
        s.live = True
        s.heard(text)
        return s

    def logged(self, kind):
        return f'"{kind}"' in W.logfile.getvalue()

    async def talk(self, s, seconds):
        for _ in range(round(seconds / 0.032)):
            s.duplex.feed(LOUD, True, True)
            await a.sleep(0.032)  # health: allow HX013 -- 32 ms microphone frame cadence

    async def hush(self, s, seconds):
        for _ in range(round(seconds / 0.032)):
            s.duplex.feed(QUIET, True, True)
            await a.sleep(0.032)  # health: allow HX013 -- 32 ms microphone frame cadence

    async def test_determined_navigation_acts_while_user_keeps_talking(self):
        s = self.session("In the file manager, create a folder named Reports, then in the text editor")
        s.duplex.feed(LOUD, True, True)
        talker = a.create_task(self.talk(s, 1.5))
        start = time.monotonic()
        result = await s.execute(call("a", OPEN))
        took = time.monotonic() - start
        await talker
        self.assertEqual(result["delivered"], 1, result)
        self.assertLess(took, 0.35, "reversible navigation must not wait for the sentence to end")
        self.assertTrue(result.get("user_speaking"), result)

    async def test_navigation_without_a_determined_target_still_waits(self):
        # The transcript names no file manager: not determined, so the old gate applies.
        s = self.session("open the")
        s.duplex.feed(LOUD, True, True)
        talker = a.create_task(self.talk(s, 1.0))
        result = await s.execute(call("a", OPEN))
        await talker
        self.assertEqual(s.done, [])
        self.assertTrue(result.get("awaiting_speech"), result)

    async def test_typing_is_never_sent_before_speech_settles(self):
        s = self.session("Type Reports")
        s.duplex.feed(LOUD, True, True)
        talker = a.create_task(self.talk(s, 1.0))
        result = await s.execute(call("a", TYPE))
        await talker
        self.assertEqual(s.done, [])
        self.assertTrue(result.get("awaiting_speech"), result)

    async def test_refusal_does_not_wait_for_the_user_to_finish(self):
        # The plan predates the request; refuse as soon as that is proven so
        # Live can hear the rest instead of dropping it behind a pending call.
        s = self.session("In the file manager, create a folder named Reports, then in the text")
        s.duplex.feed(LOUD, True, True)
        talker = a.create_task(self.talk(s, 3.0))
        start = time.monotonic()
        result = await s.execute(call("a", KEY))
        took = time.monotonic() - start
        speaking = not talker.done()
        await talker
        self.assertEqual(s.done, [])
        self.assertTrue(result.get("awaiting_speech"), result)
        self.assertTrue(speaking, "refused while the user was still talking")
        self.assertLess(took, 0.9, took)

    async def test_real_user_correction_during_playback_is_not_discarded(self):
        s = self.session("Press control shift N")
        s.duplex.play(bytes(48000))
        s.spoke_epoch = s.epoch
        s.queued = set()
        await s.enqueue_calls({"functionCalls": [call("a", KEY)]})
        s.duplex.feed(LOUD, True, True)
        talker = a.create_task(self.talk(s, 0.5))
        result = await s.execute(s.queue.get_nowait())
        await talker
        self.assertEqual(s.done, [])
        self.assertTrue(result.get("awaiting_speech"), result)

    def test_mention_and_negation_are_not_navigation_requests(self):
        from apps.desktop.scripts.windwalker_intent import determined_navigation

        for text in ("Don't open the file manager", "Is the file manager running?", "I used the file manager"):
            self.assertFalse(determined_navigation(OPEN, text), text)
        self.assertFalse(determined_navigation([{"action": "key", "key": "down"}], "go to the next page"))
        self.assertFalse(determined_navigation([{"action": "scroll", "direction": "down"}], "scroll up"))

    async def test_followup_typing_waits_for_the_rest_after_fast_navigation(self):
        s = self.session("In the file manager, create a folder named Reports, then in the text editor")
        s.queued = set()
        s.duplex.feed(LOUD, True, True)
        await s.enqueue_calls({"functionCalls": [call("a", OPEN)]})
        talker = a.create_task(self.talk(s, 1.2))
        first = await s.execute(s.queue.get_nowait())
        self.assertEqual(first["delivered"], 1, first)
        s.chain["waiting_frame"] = -1
        # The follow-up was planned from the partial words while the user talks on.
        await s.enqueue_calls({"functionCalls": [call("b", TYPE)]})
        stale = await s.execute(s.queue.get_nowait())
        await talker
        await self.hush(s, 0.7)
        self.assertEqual([op["action"] for op in s.done], ["open_app"])
        self.assertTrue(stale.get("awaiting_speech"), stale)
        # Planned after the user stopped but before their words were heard: still stale.
        await s.enqueue_calls({"functionCalls": [call("c", TYPE)]})
        blind = await s.execute(s.queue.get_nowait())
        self.assertTrue(blind.get("awaiting_speech"), blind)
        self.assertEqual([op["action"] for op in s.done], ["open_app"])
        # The rest is transcribed; a plan made from it may type.
        s.heard(" add a new last line that says reports ready.")
        await s.enqueue_calls({"functionCalls": [call("d", TYPE)]})
        done = await s.execute(s.queue.get_nowait())
        self.assertEqual(done["delivered"], 1, done)
        self.assertEqual([op["action"] for op in s.done], ["open_app", "type"])

    async def test_redirect_after_fast_navigation_drops_the_old_plan(self):
        s = self.session("Open the file manager")
        s.queued = set()
        s.duplex.feed(LOUD, True, True)
        await s.enqueue_calls({"functionCalls": [call("a", OPEN), call("b", TYPE)]})
        talker = a.create_task(self.talk(s, 0.8))
        first = await s.execute(s.queue.get_nowait())
        self.assertEqual(first["delivered"], 1, first)
        await talker
        s.heard(" actually no, open the browser instead.")
        await self.hush(s, 0.7)
        s.chain["waiting_frame"] = -1
        old = await s.execute(s.queue.get_nowait())
        self.assertTrue(old.get("awaiting_speech"), old)
        self.assertEqual([op["action"] for op in s.done], ["open_app"])

    async def test_short_correction_while_edit_is_held_invalidates_the_plan(self):
        s = self.session("Open the file manager and type Reports")
        s.duplex.feed(LOUD, True, True)
        await s.execute(call("a", OPEN))
        s.chain["waiting_frame"] = -1
        s.heard(" actually")
        await s.enqueue_calls({"functionCalls": [call("b", TYPE)]})
        pending = a.create_task(s.execute(s.queue.get_nowait()))
        await a.sleep(0)
        s.heard(" no, type Invoices instead.")
        self.assertTrue((await pending).get("awaiting_speech"))
        self.assertEqual([op["action"] for op in s.done], ["open_app"])

    async def test_stop_during_fast_navigation_turn_blocks_followups(self):
        s = self.session("Open the file manager")
        s.duplex.feed(LOUD, True, True)
        first = await s.execute(call("a", OPEN))
        self.assertEqual(first["delivered"], 1, first)
        s.line("stop")
        s.chain["waiting_frame"] = -1
        more = await s.execute(call("b", SCROLL))
        self.assertEqual(more["delivered"], 0)
        self.assertEqual([op["action"] for op in s.done], ["open_app"])


if __name__ == "__main__":
    unittest.main()

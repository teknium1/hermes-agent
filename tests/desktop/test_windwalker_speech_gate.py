"""Speech-complete gate: never act on a plan made while the user was still talking.

Live ends a server turn at 0.2-0.44 s pauses inside one sentence, so the first
tool call can arrive while the local microphone is still voiced. Offline replay
of e2e3 evidence (000309, 000721, 002813, 003742; see
~/.hermes/cache/scratch/wwswarm3/speechgate/replay.txt): every premature first
call was followed by 1.4-3.6 s of voiced microphone audio; every call made after
the sentence ended saw 0 voiced frames. Trace 000309: the model clicked for
"In the file manager, create a folder named reports. Then in the text" while
the user went on for 3.5 s and the rest of the request was lost.
"""

import asyncio as a
import base64
import io
import struct
import time
import unittest

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_correction import Desk, call

LOUD = base64.b64encode(struct.pack("<512h", *([4000, -4000] * 256))).decode()
QUIET = base64.b64encode(bytes(1024)).decode()
# Keys, not clicks: a click refreshes its target from the real display.
CLICK = [{"action": "key", "key": "ctrl+shift+n"}]
SPLIT = "In the file manager, create a folder named Reports, then in the text"
REST = " editor add a new last line that says reports ready and save the file."


class SpeechGate(unittest.IsolatedAsyncioTestCase):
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

    @staticmethod
    async def speak(s, seconds, then=None):
        # 32 ms frames, as Chromium delivers them.
        # Real-time frame pacing is the behaviour under test: the gate reads
        # monotonic microphone timestamps.
        for _ in range(round(seconds / 0.032)):
            s.duplex.feed(LOUD, True, True)
            await a.sleep(0.032)  # health: allow HX013 -- 32 ms microphone frame cadence
        if then:
            then()
        for _ in range(40):
            s.duplex.feed(QUIET, True, True)
            await a.sleep(0.032)  # health: allow HX013 -- 32 ms microphone frame cadence

    def logged(self, kind):
        return f'"{kind}"' in W.logfile.getvalue()

    async def test_split_request_is_not_acted_on_while_user_continues(self):
        s = self.session(SPLIT)
        s.duplex.feed(LOUD, True, True)  # the user is mid-word as the call lands
        talker = a.create_task(self.speak(s, 1.2, then=lambda: s.heard(REST)))
        result = await s.execute(call("a", CLICK))
        await talker
        self.assertEqual(s.done, [])
        self.assertEqual(result["delivered"], 0)
        self.assertTrue(result.get("awaiting_speech"), result)  # silent receipt
        self.assertFalse(s.used, "the turn must stay open for the full request")
        self.assertTrue(self.logged("plan_before_speech_end"))
        # A plan made after the whole sentence acts at once, on the full text.
        self.assertIn("save the file", s.turn_text)
        start = time.monotonic()
        again = await s.execute(call("b", CLICK))
        self.assertEqual(again["delivered"], 1, again)
        self.assertLess(time.monotonic() - start, 0.5)

    async def test_trace_003742_partial_with_queued_followup_plan(self):
        # Trace 003742: "... then in the text editor add a new" reached the
        # model, which planned click+key 1.96 s after that transcript; the
        # microphone stayed voiced 1.44 s after the call and the rest was
        # never transcribed. Its next step ("type Reports") was queued in the
        # same plan before the user finished.
        s = self.session("in the file manager create a folder named reports then in the text editor add a new")
        s.duplex.feed(LOUD, True, True)
        s.queued = set()
        await s.enqueue_calls({"functionCalls": [call("a", CLICK)]})
        talker = a.create_task(self.speak(s, 1.44))
        await a.sleep(0)
        s.duplex.feed(LOUD, True, True)
        await s.enqueue_calls({"functionCalls": [call("b", [{"action": "type", "text": "Reports"}])]})
        results = [await s.execute(s.queue.get_nowait()), await s.execute(s.queue.get_nowait())]
        await talker
        self.assertEqual(s.done, [])
        self.assertTrue(all(r.get("awaiting_speech") for r in results), results)
        self.assertFalse(s.used)

    async def test_finished_utterance_adds_no_latency(self):
        s = self.session("open the file manager")
        s.duplex.last_speech = time.monotonic() - 0.9  # sentence ended 0.9 s ago
        waits = []
        real_sleep = a.sleep

        async def sleep(t):
            waits.append(t)
            await real_sleep(t)

        W.a.sleep, saved = sleep, W.a.sleep
        try:
            result = await s.execute(call("a", CLICK))
        finally:
            W.a.sleep = saved
        self.assertEqual(result["delivered"], 1, result)
        # Only the per-step input pacing (0.12 s) sleeps; the gate never waits.
        self.assertEqual(waits, [0.12])
        self.assertFalse(self.logged("speech_hold"))

    async def test_brief_tail_waits_then_revalidates_full_text(self):
        # The call lands in the last syllable; nothing more is said, but the
        # late transcript shows the sentence was cut off: refuse, unconsumed.
        s = self.session("open the file manager and select")
        s.duplex.feed(LOUD, True, True)
        late = a.get_running_loop().call_later(0.2, s.heard, " the")
        result = await s.execute(call("a", CLICK))
        late.cancel()
        self.assertEqual(s.done, [])
        self.assertTrue(result.get("awaiting_speech"), result)
        self.assertTrue(self.logged("incomplete_blocked"))

    async def test_brief_tail_then_silence_acts_after_hold(self):
        s = self.session("open the file manager")
        s.duplex.feed(LOUD, True, True)
        start = time.monotonic()
        result = await s.execute(call("a", CLICK))
        held = time.monotonic() - start
        self.assertEqual(result["delivered"], 1, result)
        self.assertGreaterEqual(held, W.SPEECH_QUIET - 0.1)
        self.assertLess(held, W.SPEECH_QUIET + 0.6)

    async def test_stop_or_pause_during_hold_does_nothing(self):
        for action in ("stop", "pause"):
            with self.subTest(action=action):
                s = self.session(SPLIT)
                s.duplex.feed(LOUD, True, True)
                loop = a.get_running_loop()
                talker = a.create_task(self.speak(s, 0.5))
                loop.call_later(0.2, s.line, action)
                result = await s.execute(call("a", CLICK))
                await talker
                self.assertEqual(s.done, [])
                self.assertEqual(result["delivered"], 0)
                self.assertFalse(result.get("awaiting_speech"))

    async def test_queued_call_from_same_stale_plan_is_refused_too(self):
        # A second call generated before the sentence ended belongs to the
        # same premature plan, even though it runs after the speech stopped.
        s = self.session(SPLIT)
        s.duplex.feed(LOUD, True, True)
        s.queued = set()
        await s.enqueue_calls({"functionCalls": [call("a", CLICK), call("b", [{"action": "type", "text": "Reports"}])]})
        talker = a.create_task(self.speak(s, 1.0, then=lambda: s.heard(REST)))
        first = await s.execute(s.queue.get_nowait())
        await talker
        second = await s.execute(s.queue.get_nowait())
        self.assertEqual(s.done, [])
        self.assertTrue(first.get("awaiting_speech"))
        self.assertTrue(second.get("awaiting_speech"), second)

    async def test_followup_batches_are_not_held(self):
        s = self.session("open the file manager")
        s.duplex.last_speech = time.monotonic() - 2
        self.assertEqual((await s.execute(call("a", CLICK)))["delivered"], 1)
        s.chain["waiting_frame"] = -1
        s.duplex.feed(LOUD, True, True)  # the user talks over a follow-up
        start = time.monotonic()
        more = await s.execute(call("b", [{"action": "key", "key": "enter"}]))
        self.assertEqual(more["delivered"], 1, more)
        self.assertLess(time.monotonic() - start, W.SPEECH_QUIET)


class Wire:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        import json
        self.sent.append(json.loads(text))


class SettledWithoutTranscript(SpeechGate):
    """Live drops audio streamed while a tool call is unresolved (livewire
    runFull.jsonl), so the rest of a split request may never be transcribed.
    The SILENT receipt then invites no model turn: nothing may happen at all."""

    def setUp(self):
        super().setUp()
        self.notices = []
        W.emit = lambda kind, text="", *_: self.notices.append((kind, text))

    async def refused_split(self):
        s = self.session(SPLIT)
        s.ws = Wire()
        s.duplex.feed(LOUD, True, True)
        talker = a.create_task(self.speak(s, 1.2))  # rest of the sentence, never transcribed
        c = call("a", CLICK)
        await s.respond(c, await s.execute(c))
        await talker
        receipt = s.ws.sent[-1]["toolResponse"]["functionResponses"][0]
        self.assertEqual(receipt.get("scheduling"), "SILENT")
        self.assertTrue(receipt["response"].get("awaiting_speech"))
        return s

    def asks(self):
        return [n for n in self.notices if n[0] == "action" and "rest" in n[1]]

    async def test_settled_silence_asks_for_the_missing_part_once(self):
        s = await self.refused_split()
        retry = await s.execute(call("premature", CLICK))
        self.assertTrue(retry.get("awaiting_speech"))
        self.assertEqual(s.done, [])
        s.no_action_epoch = s.epoch
        s.turn_open = False
        later = time.monotonic() + W.REST_ASK + 0.1
        s.check_no_action(later)
        self.assertEqual(len(self.asks()), 1, self.notices)
        s.check_no_action(later + 5)
        self.assertEqual(len(self.asks()), 1, "ask once, never loop")
        # A re-plan from the same partial words is stale: refused silently, no new ask.
        c = call("b", CLICK)
        again = await s.execute(c)
        await s.respond(c, again)
        self.assertEqual(s.done, [])
        self.assertTrue(again.get("awaiting_speech"), again)
        self.assertEqual(s.ws.sent[-1]["toolResponse"]["functionResponses"][0].get("scheduling"), "SILENT")
        s.check_no_action(later + 10)
        self.assertEqual(len(self.asks()), 1)
        self.assertNotIn("realtimeInput", str(s.ws.sent), "no audio or text replayed to the model")
        # The user supplies the rest: the complete request may act.
        s.heard(REST)
        s.duplex.last_speech = time.monotonic() - 1
        done = await s.execute(call("c", CLICK))
        self.assertEqual(done["delivered"], 1, done)

    async def test_no_ask_before_settled_or_when_transcript_arrives(self):
        s = await self.refused_split()
        s.check_no_action(time.monotonic())
        self.assertEqual(self.asks(), [], "not before silence settles")
        s.heard(REST)
        s.check_no_action(time.monotonic() + W.REST_ASK + 1)
        self.assertEqual(self.asks(), [])

    async def test_stop_pause_or_new_turn_cancels_the_ask(self):
        for action in ("stop", "pause", "barge", "new"):
            with self.subTest(action=action):
                self.notices.clear()
                s = await self.refused_split()
                if action == "new":
                    s.new_turn()
                else:
                    s.line(action)
                s.check_no_action(time.monotonic() + W.REST_ASK + 1)
                self.assertEqual(self.asks(), [])


if __name__ == "__main__":
    unittest.main()

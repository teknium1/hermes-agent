"""Semantic voice stop: the model-callable end_session tool."""

import asyncio as a
import time

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_turns import LABEL, Base, call


def end(cid="e"):
    return {"toolCall": {"functionCalls": [{"id": cid, "name": "end_session", "args": {}}]}}


def halts(s):
    return [line for line in W.logfile.getvalue().splitlines() if '"halt"' in line]


class Spec(Base):
    def test_declared_with_spoken_only_contract(self):
        tools = {t["name"]: t for t in W.session_spec()["tools"]}
        self.assertIn("end_session", tools)
        desc = tools["end_session"]["description"].lower()
        self.assertIn("spoken", desc)
        self.assertIn("screen", desc)  # on-screen text never asks for it
        prompt = W.session_spec()["system_instruction"]
        self.assertIn("end_session", prompt)


class FastPath(Base):
    """Transcript-only stop: deterministic, no model call needed."""

    STOPS = [
        "Okay. I am done. You can stop now.",  # real Windows trace, verbatim
        "Okay, I'm done, you can stop now",
        "I’m done. You can stop.",
        "I am done. You can stop. Now.",
        "That's all, thanks. You can end the session.",
        "Stop sharing my screen.",
        "Share in my screen.",
        "Please stop Windwalker.",
        "End this session.",
        "Okay, stop sharing.",
        "We're done here, stop now.",
        "Stop now.",
    ]
    NOT_STOPS = [
        "Type the words you can stop now.",
        "I am done.",
        "Stop.",
        "Stop the music.",
        "You can stop the timer now.",
        "Okay. I am done with the email. Now open the browser.",
        "Write I am done you can stop now",
    ]

    def test_stop_phrases_halt_without_a_model_call(self):
        for text in self.STOPS:
            with self.subTest(text=text):
                self.setUp()
                self.speak(text)
                self.assertTrue(self.s.stop.is_set())
                self.assertIn('"reason": "voice_stop"', halts(self.s)[0])
                self.assertEqual(self.s.ws.out, [])

    def test_real_trace_split_across_chunks(self):
        for chunk in ("Okay.", " I am done.", " You can", " stop now."):
            self.speak(chunk)
        self.assertTrue(self.s.stop.is_set())

    def test_non_stops_do_not_halt(self):
        for text in self.NOT_STOPS:
            with self.subTest(text=text):
                self.setUp()
                self.speak(text)
                self.assertFalse(self.s.stop.is_set())


class EndSession(Base):
    async def run_frames(self, *frames):
        self.s.ws.frames = list(frames)
        await self.s.receive()

    async def test_garbled_transcript_still_stops_via_tool(self):
        # Live transcribed "Stop sharing my screen" as this; the regex misses it.
        self.speak("Sure. I'm sharing my screen.")
        self.assertFalse(self.s.stop.is_set())
        await self.run_frames(end())
        self.assertTrue(self.s.stop.is_set())
        self.assertIn('"reason": "voice_stop"', halts(self.s)[0])

    async def test_variant_phrase_stops(self):
        self.speak("Okay, I'm done, you can stop now.")
        await self.run_frames(end())
        self.assertTrue(self.s.stop.is_set())

    async def test_no_transcript_but_fresh_microphone_speech(self):
        # evidence-20261217-003742: no inputTranscription at all for the stop.
        self.s.duplex.last_speech = time.monotonic()
        await self.run_frames(end())
        self.assertTrue(self.s.stop.is_set())

    async def test_without_user_speech_is_refused(self):
        # Only a screen (no speech) can have prompted this call.
        await self.run_frames(end())
        self.assertFalse(self.s.stop.is_set())
        r = self.responses()[0]
        self.assertEqual(r["name"], "end_session")
        self.assertIn("error", r["response"])

    async def test_followup_after_screen_result_is_refused(self):
        # The model asks to end after reading a tool result (a screen), with no
        # speech since: on-screen text must never end the session.
        self.speak("Open the settings page")
        self.s.last_result_at = time.monotonic()
        await self.run_frames(end())
        self.assertFalse(self.s.stop.is_set())

    async def test_ordinary_screen_question_does_not_authorize_stop(self):
        self.speak("What is on my screen?")
        await self.run_frames(end())
        self.assertFalse(self.s.stop.is_set())

    async def test_dictation_is_refused(self):
        self.speak("Type the words stop sharing now.")
        await self.run_frames(end())
        self.assertFalse(self.s.stop.is_set())

    async def test_mid_batch_cancels_pending_steps(self):
        self.speak("put a label here")
        epoch = self.s.epoch
        self.s.queue.put_nowait({**call("q", [LABEL]), "_epoch": epoch})
        self.speak(" stop, I'm done")  # appended to the same turn
        await self.run_frames(end())
        self.assertTrue(self.s.stop.is_set())
        self.assertNotEqual(self.s.epoch, epoch)
        q = self.s.queue.get_nowait()
        r = await self.s.execute(q)
        self.assertEqual(r.get("delivered"), 0)
        self.assertEqual(self.s.authorized, [])

    async def test_no_input_after_stop(self):
        self.speak("I'm done, stop")
        await self.run_frames(end())
        r = await self.s.execute(call("late", [LABEL]))
        self.assertEqual(r.get("delivered"), 0)
        self.assertEqual(self.s.authorized, [])

    async def test_unknown_or_desktop_routing_unchanged(self):
        self.speak("put a label here")
        await self.run_frames({"toolCall": {"functionCalls": [{"id": "d", "name": "desktop", "args": {"steps": [LABEL]}}]}})
        self.assertFalse(self.s.stop.is_set())
        self.assertEqual(self.s.queue.qsize(), 1)


if __name__ == "__main__":
    import unittest

    unittest.main()

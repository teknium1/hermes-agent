"""Voice in, text out: Windwalker never plays audio; finished answers show as HUD text.

Live native-audio models answer only in AUDIO (their sole supported response
modality), so the worker keeps that modality, discards the audio and shows the
output transcription. Speech that a tool call overtakes is speculative ("Done,
I saved it" before the save ran) and must never reach the screen.
"""

import base64
import os
from unittest.mock import patch

from apps.desktop.scripts import windwalker as W
from apps.desktop.scripts import windwalker_live as live
from tests.desktop.test_windwalker_turns import LABEL, Base, FakeWS, call

AUDIO = base64.b64encode(b"\x01\x02" * 8).decode()
COMPLETE = {"serverContent": {"turnComplete": True}}


def speech(text):
    return {"serverContent": {"outputTranscription": {"text": text},
                              "modelTurn": {"parts": [{"inlineData": {"data": AUDIO}}]}}}


class TextReplies(Base):
    async def receive(self, frames):
        self.s.ws = FakeWS(frames)
        await self.s.receive()

    def test_no_talkback_mode_and_vendor_modality(self):
        self.assertFalse(hasattr(W, "SPEAK"))
        with patch.dict(os.environ, {"HUD_SPEAK": "1", "HUD_WINDWALKER_THINKING": ""}):
            spec = W.session_spec()
        text = spec["system_instruction"]
        self.assertIn("cannot hear you", text)
        self.assertIn("shown as text", text)
        self.assertIn("Never claim an unverified result", text)
        setup = live.google_setup(spec)
        self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertIn("outputAudioTranscription", setup)

    async def test_finished_answer_is_text_and_speculative_speech_never_shows(self):
        s = self.s
        s.live = True
        self.speak("add a line and save the file")
        await self.receive([speech("Done, I saved "), speech("the file."),
                            {"toolCall": {"functionCalls": [call("a", [LABEL])]}}, speech(" It is saved.")])
        s.queue.get_nowait()
        await self.receive([COMPLETE])
        self.assertFalse([t for k, t in self.events if k == "reply" and "saved" in t], self.events)
        s.new_turn()
        self.speak("What is the title of this page?")
        await self.receive([speech("The title is "), speech("Budget 2026."), COMPLETE])
        self.assertIn(("reply", "The title is Budget 2026."), self.events)
        self.assertFalse([k for k, _ in self.events if k.startswith("audio-") and k != "audio-open"], self.events)

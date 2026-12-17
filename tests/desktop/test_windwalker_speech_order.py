"""Speech that precedes a tool call is speculative; a finished answer is not.

Frame order mirrors a real Live trace: a tool result, then the model speaks
("Actually, let's finish saving"), then sends the next tool call.
"""

import base64

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_turns import LABEL, Base, FakeWS, call

AUDIO = base64.b64encode(b"\x01\x02" * 8).decode()


def speech(text):
    return {
        "serverContent": {
            "outputTranscription": {"text": text},
            "modelTurn": {"parts": [{"inlineData": {"data": AUDIO}}]},
        }
    }


class SpeechOrder(Base):
    def setUp(self):
        super().setUp()
        W.SPEAK = self.s.live = True
        self.speak("add a line and save the file")
        self.s.line("mic " + base64.b64encode(bytes(1024)).decode())

    async def receive(self, frames):
        self.s.ws = FakeWS(frames)
        await self.s.receive()

    def kinds(self):
        return [k for k, _ in self.events if k.startswith("audio-")]

    async def test_speak_enabled_empty_turn_is_not_silent_forever(self):
        complete = {"serverContent": {"turnComplete": True}}
        notice = ("action", "No action taken · try rephrasing")
        await self.receive([complete])
        self.s.check_no_action(self.s.heard_at + 1)
        self.assertNotIn(notice, self.events)
        self.s.check_no_action(self.s.heard_at + W.FIRST_INPUT_WINDOW + 1)
        self.assertEqual(self.events.count(notice), 1)
        self.s.new_turn()
        self.speak("What is on the page?")
        await self.receive([speech("Not saved."), complete, complete])
        self.s.check_no_action(self.s.heard_at + W.FIRST_INPUT_WINDOW + 1)
        self.assertEqual(self.events.count(notice), 1)

    async def test_speech_then_call_cancels_speculative_audio_only(self):
        await self.receive([
            speech("Done, I saved "),
            speech("the file."),
            {"toolCall": {"functionCalls": [call("a", [LABEL])]}},
            speech(" It is saved."),
        ])
        self.assertEqual(self.kinds(), ["audio-play", "audio-play", "audio-flush"])
        self.assertNotIn("saved", self.s.checkpoint.reply)
        # The user's microphone audio is not part of the cancelled output.
        self.assertEqual(self.s.duplex.frames.qsize(), 1)
        self.assertEqual(self.s.queue.qsize(), 1)

    async def test_finished_answer_and_replayed_call_keep_audio(self):
        await self.receive([
            speech("The file is already saved."),
            {"serverContent": {"turnComplete": True}},
            {"toolCall": {"functionCalls": [call("b", [LABEL])]}},
        ])
        self.s.queue.get_nowait()  # "b" ran; only "c" below is a replay
        self.s.answered.update({"b", "c"})
        await self.receive([
            {"serverContent": {"turnComplete": True}},
            speech("Still saved."),
            {"toolCall": {"functionCalls": [call("c", [LABEL])]}},
        ])
        self.assertNotIn("audio-flush", self.kinds())
        self.assertEqual(self.kinds().count("audio-play"), 2)

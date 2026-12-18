"""Speech that precedes a tool call is speculative; a finished answer is shown as text.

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
        self.s.live = True
        self.speak("add a line and save the file")
        self.s.line("mic " + base64.b64encode(bytes(1024)).decode())

    async def receive(self, frames):
        self.s.ws = FakeWS(frames)
        await self.s.receive()

    def kinds(self):
        # Voice in, text out: a shown reply is the only output; audio never plays.
        assert not [k for k, _ in self.events if k.startswith("audio-")], self.events
        return [k for k, _ in self.events if k == "reply"]

    async def test_empty_turn_is_not_silent_forever(self):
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

    async def test_no_navigation_reminder_during_reasoning_or_wait_for_input(self):
        for status in ({"interactionStatus": "IN_PROGRESS"}, {"waitingForInput": True}):
            self.s.new_turn()
            self.speak("Switch to the budget tab.")
            await self.receive([{"serverContent": {"turnComplete": True, **status}}])
            self.assertEqual(self.s.ws.out, [])

    async def test_empty_navigation_gets_one_context_only_prompt_without_renewing_authority(self):
        complete = {"serverContent": {"turnComplete": True}}
        self.s.new_turn()
        self.speak("Go to the client budget tab in the Home group. Set the name to April.")
        stamp = (self.s.epoch, self.s.heard_at, self.s.last_chunk)
        await self.receive([complete, complete])
        self.assertEqual(len(self.s.ws.out), 1)
        prompt = self.s.ws.out[0]["realtimeInput"]["text"]
        self.assertNotIn("April", prompt)
        self.assertEqual(stamp, (self.s.epoch, self.s.heard_at, self.s.last_chunk))
        self.assertFalse(self.s.used)
        self.assertTrue(self.s.queue.empty())
        for text in ("Go to the report tab and", "Go to the tab. Cancel that.", "Read the number without changing anything."):
            self.s.new_turn()
            self.speak(text)
            await self.receive([complete])
            self.assertEqual(self.s.ws.out, [])
        self.s.new_turn()
        self.speak("Switch to the budget tab.")
        await self.receive([speech("Which one?"), complete])
        self.assertEqual(self.s.ws.out, [])

    async def test_readback_drops_stale_speech_until_current_image_is_sent(self):
        s = self.s
        s.new_turn()
        self.speak("Read the number on screen without changing anything.")
        complete = {"serverContent": {"turnComplete": True}}
        await self.receive([speech("Old number"), speech("123")])
        self.assertEqual(s.ws.out, [])  # realtimeInput during speech cancels the question
        await self.receive([complete, speech("123"), complete])
        self.assertEqual(self.kinds(), [])
        self.assertEqual(len(s.ws.out), 1)
        self.assertIn("observe", s.ws.out[0]["realtimeInput"]["text"])
        self.assertNotIn("Old number", s.checkpoint.text())
        self.assertFalse(s.sent or s.authorized)
        await s.respond(call("stale", []), {"read_only": True, "fresh_frame": False})
        await self.receive([speech("still stale"), complete])
        self.assertEqual(self.kinds(), [])
        s.check_no_action(s.heard_at + W.FIRST_INPUT_WINDOW + 1)
        self.assertIn(("action", "Couldn't verify the current screen"), self.events)
        self.assertNotIn(("action", "No action taken · try rephrasing"), self.events)
        s._shared_jpeg = (s.epoch, s.frame, "jpeg")
        await s.respond(call("fresh", []), {"read_only": True, "fresh_frame": True, "frame": s.frame})
        await self.receive([speech("New number"), complete])
        self.assertEqual(self.kinds(), ["reply"])
        self.assertIn(("reply", "New number"), self.events)

    async def test_interrupted_readback_never_nudges_a_cancelled_question(self):
        self.s.new_turn()
        self.speak("Read the number on screen without changing anything.")
        await self.receive([speech("Old number"), {"serverContent": {"interrupted": True}},
                            {"serverContent": {"turnComplete": True}}])
        self.assertEqual(self.s.ws.out, [])
        self.assertFalse(self.s.turn_text)

    async def test_speech_then_call_cancels_speculative_reply_only(self):
        await self.receive([
            speech("Done, I saved "),
            speech("the file."),
            {"toolCall": {"functionCalls": [call("a", [LABEL])]}},
            speech(" It is saved."),
            {"serverContent": {"turnComplete": True}},
        ])
        self.assertEqual(self.kinds(), [])
        self.assertNotIn("saved", self.s.checkpoint.reply)
        # The user's microphone audio is not part of the cancelled output.
        self.assertEqual(self.s.duplex.frames.qsize(), 1)
        self.assertEqual(self.s.queue.qsize(), 1)

    async def test_finished_answer_and_replayed_call_keep_reply(self):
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
            {"serverContent": {"turnComplete": True}},
        ])
        self.assertEqual(self.kinds(), ["reply", "reply"])
        self.assertIn(("reply", "The file is already saved."), self.events)

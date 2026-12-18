"""A delayed edit must not borrow permission from a readback request."""
import asyncio
import base64
import io
import time

from PIL import Image

from tests.desktop.test_windwalker_turns import Base, call


class ReadOnly(Base):
    async def test_looking_before_a_click_does_not_turn_it_into_a_read_only_request(self):
        self.speak("Click Copy in the open context menu.")
        s = self.s
        s.live = True
        s._shared_jpeg = (s.epoch, s.frame, "jpeg")
        receipt = await s.execute(call("look", [{"action": "observe"}]))
        self.assertFalse(receipt.get("read_only"), receipt)
        self.assertIn("continue", receipt["note"].lower())
        self.assertFalse(s.used or s.sent)

    async def test_question_waits_for_this_turn_and_attaches_only_the_new_image(self):
        s = self.s
        s.live = True
        self.speak("What does the status say now?")
        s._frame_sent = asyncio.Event()
        s._shared_jpeg = (s.epoch - 1, s.frame, "stale")
        look = call("look", [{"action": "observe"}])
        task = asyncio.create_task(s.handle_call(look))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        # The idle video loop was already halfway through its one-second wait.
        # A readback should wake it without marking an input or reusing old pixels.
        await asyncio.wait_for(s.next_capture(time.monotonic() - 0.5), 0.2)
        self.assertFalse(task.done())
        buf = io.BytesIO()
        Image.new("RGB", (750, 450), "red").save(buf, "JPEG")
        s.frame += 1
        s._shared_jpeg = (s.epoch, s.frame, base64.b64encode(buf.getvalue()).decode())
        s._frame_sent.set()
        await asyncio.wait_for(task, 3)
        reply = self.responses()[0]
        self.assertTrue(reply["response"]["fresh_frame"])
        self.assertTrue(reply["response"]["read_only"])
        self.assertEqual(reply["parts"][0]["inlineData"]["data"], s._shared_jpeg[2])
        image = Image.open(io.BytesIO(base64.b64decode(reply["parts"][0]["inlineData"]["data"])))
        self.assertGreater(image.getpixel((0, 0))[0], 240)
        self.assertTrue((await s.execute(look))["duplicate"])
        self.assertFalse(s.used or s.authorized or s.sent)

    async def test_explicit_number_readback_leads_with_value_not_status_recap(self):
        self.speak("Did it save? Read the number on screen without changing anything.")
        s = self.s
        s.live = True
        s._shared_jpeg = (s.epoch, s.frame, "jpeg")
        look = call("now", [{"action": "observe"}])
        await s.handle_call(look)
        note = self.responses()[0]["response"]["note"]
        self.assertIn("number first", note)
        self.assertIn("previous", note)
        s.new_turn()
        self.speak("Read every line without editing it.")
        s._shared_jpeg = (s.epoch, s.frame, "jpeg")
        self.assertNotIn("number first", (await s.execute(look))["note"])

    async def test_late_edit_during_readback(self):
        self.speak("Change only the number on the second line from 17 to 42. Save the file.")
        self.s.turn_open = False
        self.s.last_chunk -= 30
        self.speak("Read every line of this document aloud without editing it.")
        proposal = call("late", [{"action": "click", "x": 220, "y": 90},
                                 {"action": "type", "text": "42"}, {"action": "key", "key": "ctrl+s"}])
        receipt = await self.s.execute(proposal)
        self.assertEqual(self.s.authorized, [])
        self.assertTrue(receipt["read_only"])
        self.assertEqual(receipt["delivered"], 0)
        self.assertTrue((await self.s.execute(proposal))["duplicate"])

    async def test_dictation_containing_constraint_is_content(self):
        self.speak("Type the words read this without editing it")
        self.assertFalse(self.s.readback_only())

"""A copy shortcut is not an observation: the model never sees the clipboard."""

import unittest

from tests.desktop.test_windwalker_turns import Base, call


def key(k):
    return {"action": "key", "key": k}


class ClipboardNote(Base):
    async def run_batch(self, steps):
        self.s.show_label = lambda op: None
        self.speak("Select all the text and read it back to me")

        async def step(op, epoch):
            pass

        async def observe(epoch):
            return True

        async def no_refresh(op, epoch):
            return None

        self.s.step = step
        self.s.refresh_target = no_refresh
        self.s.observe_after_action = observe
        return await self.s.execute(call("a", steps))

    async def test_copy_tells_model_to_read_the_new_screen(self):
        res = await self.run_batch([{"action": "click", "x": 500, "y": 500}, key("ctrl+a"), key("cmd+c")])
        self.assertEqual(res["delivered"], 3)
        self.assertTrue(res["fresh_frame"])
        self.assertIn("clipboard", res["note"])
        self.assertIn("newest screen", res["note"])

    async def test_batches_without_copy_keep_the_short_note(self):
        res = await self.run_batch([key("ctrl+a"), {"action": "type", "text": "Silver Mountain 42"}, key("ctrl+v")])
        self.assertEqual(res["delivered"], 3)
        self.assertNotIn("clipboard", res["note"])


if __name__ == "__main__":
    unittest.main()

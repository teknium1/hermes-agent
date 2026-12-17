"""A delayed edit must not borrow permission from a readback request."""
from tests.desktop.test_windwalker_turns import Base, call


class ReadOnly(Base):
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

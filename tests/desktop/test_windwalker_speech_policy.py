"""One reply policy: voice in, short on-screen text out.

Live native-audio models always answer in AUDIO (the only modality they
support) and run function calls NON_BLOCKING by default, so every unneeded
reply is billed audio and wall time before the next tool call. The audio is
never played; only its transcript is shown, so the prompt must say so. A
spoken-reply e2e trace spent ~12 s after a refused batch telling the user
which shortcut to press instead of acting: replies may never coach the user
through steps a tool can do.
"""

import os
import unittest
from unittest.mock import patch

from apps.desktop.scripts import windwalker as W


def spec():
    with patch.dict(os.environ, {"HUD_WINDWALKER_THINKING": ""}):
        return W.session_spec()


class SpeechPolicy(unittest.TestCase):
    def test_one_wire_contract(self):
        self.assertEqual(
            set(spec()),
            {"model", "input_audio_transcription", "output_audio_transcription", "vad",
             "system_instruction", "tools"},
        )

    def test_acts_instead_of_coaching_and_replies_only_when_needed(self):
        text = spec()["system_instruction"]
        self.assertIn("use the desktop tool instead of coaching", text)
        self.assertIn("point with labels without operating the app", text)
        self.assertIn("Never claim an unverified result", text)
        self.assertIn("No preambles, progress narration", text)
        self.assertIn("clarifying question", text)
        self.assertIn("same requested result", text)
        self.assertIn("unrelated numbers", text)
        self.assertIn("requested value first", text)
        self.assertNotIn("Speak only", text)

    def test_policy_stays_short(self):
        # The policy rides on every turn; keep it a sentence or two.
        self.assertLess(len(spec()["system_instruction"]), 2600)


if __name__ == "__main__":
    unittest.main()

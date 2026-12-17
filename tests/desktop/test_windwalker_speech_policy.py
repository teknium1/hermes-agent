"""Actions-only vs Speak back: one model contract, two speech policies.

Live native-audio models always answer in AUDIO (the only modality they
support) and run function calls NON_BLOCKING by default, so every unneeded
spoken turn is billed audio and wall time before the next tool call. Actions
only discards that audio locally, so the prompt must tell the model nobody
hears it. A Speak back e2e trace spent
~12 s after a refused batch telling the user which shortcut to press instead
of acting; neither mode may coach the user through steps a tool can do.
"""

import os
import unittest
from unittest.mock import patch

from apps.desktop.scripts import windwalker as W


def spec(speak):
    with patch.object(W, "SPEAK", speak), patch.dict(os.environ, {"HUD_WINDWALKER_THINKING": ""}):
        return W.session_spec()


class SpeechPolicy(unittest.TestCase):
    def test_modes_share_one_wire_contract(self):
        # Only the instruction text may differ: no mode-specific vendor keys
        # the minting gateway could refuse, same tools, same audio/VAD config.
        quiet, spoken = spec(False), spec(True)
        self.assertEqual(set(quiet), set(spoken))
        for key in quiet:
            if key != "system_instruction":
                self.assertEqual(quiet[key], spoken[key], key)
        self.assertEqual(
            set(quiet),
            {"model", "input_audio_transcription", "output_audio_transcription", "vad",
             "system_instruction", "tools"},
        )

    def test_both_modes_act_instead_of_coaching(self):
        for speak in (False, True):
            text = spec(speak)["system_instruction"]
            with self.subTest(speak=speak):
                self.assertIn("use the desktop tool instead of coaching", text)
                self.assertIn("point with labels without operating the app", text)
                self.assertIn("Never claim an unverified result", text)

    def test_actions_only_knows_its_audio_is_unheard(self):
        text = spec(False)["system_instruction"]
        self.assertIn("The user cannot hear you", text)
        self.assertIn("end the turn without words", text)
        self.assertNotIn("answer a question", text)
        # A model told only "never speak" still narrated; the old line is gone.
        self.assertNotIn("Be silent; never speak.", text)

    def test_speak_back_keeps_answers_optional(self):
        text = spec(True)["system_instruction"]
        self.assertIn("Speak only to answer a question", text)
        self.assertNotIn("The user cannot hear you", text)
        self.assertIn("No preambles, progress narration", text)
        self.assertIn("same requested result", text)
        self.assertIn("unrelated numbers", text)
        self.assertIn("requested value first", text)

    def test_policies_stay_short(self):
        # The policy rides on every turn; keep it a sentence or two.
        for speak in (False, True):
            base = spec(speak)["system_instruction"]
            self.assertLess(len(base), 2600, speak)


if __name__ == "__main__":
    unittest.main()

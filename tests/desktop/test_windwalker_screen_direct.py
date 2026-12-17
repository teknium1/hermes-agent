"""HUD_WINDWALKER_DIRECT=1: user-initiated testing drops the broad title/app blacklist.

Credential surfaces, unidentifiable windows and target identity
stay protected in every mode.
"""

import os
import unittest
from unittest import mock

from tests.desktop.test_windwalker_screen import EDITOR, OWNER, TERM, Fake, row

TERM_NAMED_FILE = row(0x11, 100, 0, 0, 1000, 500, "gedit.Gedit", "terminal-notes.txt - gedit")
PROMPT = row(0x40, 400, 300, 100, 300, 200, "polkit.Polkit", "Authentication Required")
HUD = row(0x50, int(OWNER), 0, 0, 1, 1, "electron.Hermes", "Windwalker")
UNTITLED = row(0x60, 5, 0, 0, 1, 1, "x.Y", " ")


def split(r):
    parts = r.split(None, 9)
    return parts + [""] * (10 - len(parts))


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class DirectBlocked(unittest.TestCase):
    def test_default_mode_keeps_blacklist(self):
        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": ""}):
            s = Fake([], [])
            self.assertTrue(s.blocked(split(TERM)))
            # The title-only match is the broad blacklist this mode removes.
            self.assertTrue(s.blocked(split(TERM_NAMED_FILE)))

    def test_direct_mode_drops_title_and_app_blacklist(self):
        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": "1"}):
            s = Fake([], [])
            self.assertFalse(s.blocked(split(TERM_NAMED_FILE)))
            self.assertFalse(s.blocked(split(TERM)))
            self.assertFalse(s.blocked(split(EDITOR)))

    def test_direct_mode_allows_hud_but_keeps_credential_and_identity(self):
        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": "1"}):
            s = Fake([], [])
            self.assertFalse(s.blocked(split(HUD)))
            self.assertTrue(s.blocked(split(PROMPT)))
            self.assertTrue(s.blocked(split(UNTITLED)))
            with mock.patch.dict(os.environ, {"HUD_OWNER_PID": ""}):
                self.assertRaises(ValueError, s.blocked, split(EDITOR))

    def test_direct_mode_click_reaches_terminal_named_editor(self):
        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": "1"}):
            s = Fake([TERM_NAMED_FILE], [0x11], active=0x11)
            s.see()
            s.act({"action": "click", "x": 100, "y": 100}, 0)
            self.assertEqual(s.expected, str(0x11))
        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": ""}):
            s = Fake([TERM_NAMED_FILE], [0x11], active=0x11)
            s.see()
            self.assertRaisesRegex(ValueError, "Protected", s.act, {"action": "click", "x": 100, "y": 100}, 0)

    def test_direct_mode_click_on_credential_prompt_refused(self):
        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": "1"}):
            s = Fake([EDITOR, PROMPT], [0x10, 0x40])
            s.see()
            self.assertRaisesRegex(ValueError, "Protected", s.act, {"action": "click", "x": 450, "y": 300}, 0)


if __name__ == "__main__":
    unittest.main()
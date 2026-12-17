"""X11 click targeting: a click must land in the window it was aimed at before the batch continues."""

import os
import unittest
from unittest import mock

from tests.desktop.test_windwalker_screen import CALC, EDITOR, OWNER, Fake, row


class ClickFake(Fake):
    """Clicking activates `lands_on` (None: focus stays put, e.g. a menu grab ate the click)."""

    lands_on = None

    def xd(self, *args):
        out = super().xd(*args)
        if args[0] == "mousemove" and self.lands_on is not None:
            self.active_wid = self.lands_on
        return out


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class ClickTarget(unittest.TestCase):
    def test_focus_distinguishes_missing_and_ambiguous_titles(self):
        s = ClickFake([EDITOR, CALC], [0x10, 0x30], active=0x10)
        with self.assertRaisesRegex(ValueError, "^No window$"):
            s.focus({"text": "not an open window"}, 0)
        s.rows = [row(i, 100, 0, 0, 300, 200, "Editor", "Document") for i in (0x10, 0x30)]
        with self.assertRaisesRegex(ValueError, "^Ambiguous window$"):
            s.focus({"text": "Document"}, 0)

    def test_click_swallowed_by_other_apps_menu_stops_batch(self):
        # Files (on top, right half) holds focus with a context menu open; the click aimed at the
        # editor only dismisses that menu. Later keys must not be typed into Files.
        files = row(0x40, 400, 600, 0, 400, 500, "org.gnome.Nautilus", "Files")
        s = ClickFake([EDITOR, files], [0x10, 0x40], active=0x40)
        s.see()
        with self.assertRaisesRegex(ValueError, "did not reach"):
            s.act({"action": "click", "x": 100, "y": 400}, 0)
        self.assertTrue(any(c[:2] == ("xd", "mousemove") for c in s.calls))

    def test_click_that_activates_target_is_accepted(self):
        files = row(0x40, 400, 600, 0, 400, 500, "org.gnome.Nautilus", "Files")
        s = ClickFake([EDITOR, files], [0x10, 0x40], active=0x40)
        s.lands_on = 0x10
        s.see()
        s.act({"action": "click", "x": 100, "y": 400}, 0)
        self.assertEqual(s.expected, str(0x10))

    def test_another_document_in_same_process_is_not_the_target(self):
        other = row(0x40, 100, 600, 0, 400, 500, "gedit.Gedit", "Other document")
        s = ClickFake([EDITOR, other], [0x10, 0x40], active=0x40)
        s.see()
        with self.assertRaisesRegex(ValueError, "did not reach"):
            s.act({"action": "click", "x": 100, "y": 400}, 0)

    def test_click_opening_same_app_dialog_is_accepted(self):
        s = ClickFake([EDITOR, CALC], [0x10, 0x30], active=0x30, transient={0x50: 0x10})
        s.rows = s.rows + [row(0x50, 100, 200, 100, 300, 200, "gedit.Gedit", "Save As")]
        s.lands_on = 0x50
        s.see()
        s.act({"action": "click", "x": 100, "y": 400}, 0)
        self.assertEqual(s.expected, str(0x50))


if __name__ == "__main__":
    unittest.main()

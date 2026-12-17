"""A shortcut that opens the target's own dialog is delivered, not "Input unavailable".

cua-driver (X11, foreground delivery) sends the chord, then fails because its focus guard
cannot hand focus back: the new dialog owns it. Reproduced on Xvfb with Nautilus
Ctrl+Shift+N. Only that report, for a same-process transient of the target, is accepted.
"""

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.desktop.test_windwalker_screen import EDITOR, OWNER, TERM, Fake, row

SENT = (
    "the input was sent, but the prior focus could not be restored: not_restored "
    "(focus 0x400005->0x40009a, active 0x10->0x11)"
)
DIALOG = row(0x11, 100, 200, 100, 400, 200, "gedit.Gedit", "New Folder")
FOREIGN = row(0x11, 300, 200, 100, 400, 200, "other.Other", "New Folder")
TERM_DIALOG = row(0x11, 100, 200, 100, 400, 200, "xterm.XTerm", "bash")


def opening(rows, *, message=SENT, transient=True, opens=0x11):
    s = Fake(rows, [0x10, 0x11], transient={0x11: 0x10} if transient else {})

    def key(k, **_):
        s.calls.append(("key", k))
        s.active_wid = opens
        return SimpleNamespace(ok=False, message=message)

    s.b.key = key
    s.see()
    return s


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class DialogShortcut(unittest.TestCase):
    def test_shortcut_opening_own_dialog_is_delivered(self):
        s = opening([EDITOR, DIALOG])
        s.act({"action": "key", "key": "ctrl+shift+n"}, 0)
        self.assertIn(("key", "ctrl+shift+n"), s.calls)
        # Follow-up typing into the dialog is accepted as a same-app transient.
        s.act({"action": "type", "text": "archive"}, 0)
        self.assertEqual(s.expected, str(0x11))

    def test_other_driver_failures_still_fail(self):
        s = opening([EDITOR, DIALOG], message="hotkey failed: xdo error")
        with self.assertRaisesRegex(ValueError, "Input unavailable"):
            s.act({"action": "key", "key": "ctrl+shift+n"}, 0)

    def test_focus_moving_to_unrelated_window_still_fails(self):
        s = opening([EDITOR, DIALOG], transient=False)
        with self.assertRaisesRegex(ValueError, "Input unavailable"):
            s.act({"action": "key", "key": "ctrl+shift+n"}, 0)

    def test_focus_staying_on_target_still_fails(self):
        s = opening([EDITOR, DIALOG], opens=0x10)
        with self.assertRaisesRegex(ValueError, "Input unavailable"):
            s.act({"action": "key", "key": "ctrl+shift+n"}, 0)

    def test_dialog_from_another_process_is_refused(self):
        s = opening([EDITOR, FOREIGN])
        with self.assertRaisesRegex(ValueError, "Protected window"):
            s.act({"action": "key", "key": "ctrl+shift+n"}, 0)

    def test_protected_dialog_is_refused(self):
        s = opening([EDITOR, TERM_DIALOG])
        with self.assertRaisesRegex(ValueError, "Protected window"):
            s.act({"action": "key", "key": "ctrl+shift+n"}, 0)

    def test_type_failure_is_never_reinterpreted(self):
        s = opening([EDITOR, DIALOG])
        s.b.type_text = lambda t, **_: SimpleNamespace(ok=False, message=SENT)
        with self.assertRaisesRegex(ValueError, "Input unavailable"):
            s.act({"action": "type", "text": "x"}, 0)


if __name__ == "__main__":
    unittest.main()

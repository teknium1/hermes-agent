import os
import unittest
from unittest.mock import patch, Mock

from apps.desktop.scripts import windwalker_win32 as win32
from apps.desktop.scripts.windwalker_intent import IntentGate
from tests.desktop.test_windwalker_native import Fake, win


@patch.dict(os.environ, HUD_OWNER_PID="999", HUD_WINDWALKER_DIRECT="1")
class Direct(unittest.IsolatedAsyncioTestCase):
    def test_resolve_visible_click_when_hud_owns_focus(self):
        seat = Fake([win(10, 100, "Notes"), win(11, 999, "Hermes HUD")])
        seat.native_size = (3840, 2160)
        seat.expected = None
        seat.activate_window = Mock(return_value=10)
        hit = dict(pid=100, window_id=10, root_owner=10, foreground=11)
        with patch.object(win32, "point_owner", return_value=hit), patch.object(win32, "window_geometry", return_value=(100, (0, 0, 3840, 2160))):
            seat.focus_point({"x": 90, "y": 145}, 0)
        self.assertEqual(seat.expected, "10")
        seat.activate_window.assert_called_once_with(seat.wins[0], 0)

    def test_direct_does_not_blacklist_titles_or_allow_our_hud(self):
        seat = Fake([])
        doc = win(10, 100, "Terminal setup - Editor")
        self.assertFalse(seat.blocked(doc))
        self.assertFalse(seat.sensitive(doc))
        self.assertTrue(seat.blocked(win(11, 999, "Hermes HUD")))
        self.assertTrue(seat.sensitive(win(12, 120, "Password")))
        with patch.dict(os.environ, HUD_WINDWALKER_DIRECT="0"):
            self.assertTrue(seat.blocked(doc))

    async def test_direct_allows_select_all_during_partial_edit(self):
        gate = IntentGate()
        gate.guard = Mock()
        gate.intent_heard("In Notepad change only the number on the second line from 17 to 42. Save the file.")
        steps = [{"action": "key", "key": "ctrl+a"}, {"action": "key", "key": "home"}]
        with patch("builtins.print", side_effect=lambda *_a, **_k: gate.intent_reply("cleared")):
            await gate.authorize(steps, 1)
            with patch.dict(os.environ, HUD_WINDWALKER_DIRECT="0"):
                with self.assertRaisesRegex(ValueError, "Select all exceeds edit scope"):
                    await gate.authorize(steps, 1)

    async def test_direct_skips_dialog_but_keeps_the_stopping_gate(self):
        gate = IntentGate()
        gate.guard = Mock()
        gate.intent_heard("Switch applications")
        with patch("builtins.print", side_effect=lambda *_a, **_k: gate.intent_reply("cleared")), patch.object(gate, "confirm") as confirm:
            await gate.authorize([{"action": "key", "key": "alt+f4"}], 1)
            confirm.assert_not_awaited()
        gate.guard.side_effect = ValueError("Stopped")
        with self.assertRaisesRegex(ValueError, "Stopped"):
            await gate.check_target({"action": "click"}, 1)

    async def test_no_per_action_dialog_or_foreground_lookup_in_direct_mode(self):
        gate = IntentGate()
        gate.guard = Mock()
        gate.control_context = Mock(side_effect=AssertionError("unexpected AX check"))
        gate.intent_heard("Save my changes")
        await gate.check_target({"action": "click", "x": 90, "y": 145}, 1)
        gate.control_context.assert_not_called()

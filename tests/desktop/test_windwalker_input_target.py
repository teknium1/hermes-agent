"""Keyboard input reaches the verified window without per-step driver window lookups.

Windows traces showed batches refused after 1 and 2 delivered inputs: before every key, type
or scroll ``act`` ran a vision capture only to set the driver's sticky pid/window, and the
driver answered ``No window with window_id ... exists`` for the live foreground HWND after
~1.7 s. An exact pid+window capture does no lookup or verification, so it bought only latency
and a failure mode. Target verification stays with ``current()``/``accept_active()`` and, on
Windows, an exact foreground HWND+pid check immediately before SendInput.
"""

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from apps.desktop.scripts import windwalker_win32 as w32
from apps.desktop.scripts.windwalker_superkey import win_vks
from tests.desktop.test_windwalker_native import OWNER, Fake, translate_key, win

from tools.computer_use.cua_backend import CuaDriverBackend

MISSING = (
    "cua-driver get_window_state failed: No window with window_id 10 exists. "
    "Call list_windows for candidates."
)


def failing_capture(s):
    def capture(mode, app=None, pid=None, window_id=None):
        s.calls.append(("capture", mode, window_id))
        raise RuntimeError(MISSING)

    return capture


def armed(s):
    s.b._set_active_target = lambda t: s.calls.append(("arm", t["pid"], t["window_id"]))
    return s


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class InputTarget(unittest.TestCase):
    def setUp(self):
        # Exercise the driver route on every host. WindowsDirectInput covers SendInput separately.
        self.enterContext(mock.patch.object(Fake, "win32_native", return_value=False))
        self.enterContext(mock.patch("apps.desktop.scripts.windwalker_superkey.needs_native", return_value=False))
        self.apps = [win(10, 100, "Notes.txt", z=5), win(20, 200, "Calculator", z=4)]

    def test_batch_of_keys_survives_a_driver_that_cannot_resolve_the_window(self):
        s = armed(Fake(self.apps))
        s.b.capture = failing_capture(s)
        for op in (
            {"action": "key", "key": "ctrl+a"},
            {"action": "type", "text": "hello"},
            {"action": "key", "key": "return"},
            {"action": "scroll", "direction": "down"},
        ):
            s.act(op, 0)
        self.assertEqual(
            [c for c in s.calls if c[0] in ("key", "type", "scroll")],
            [("key", translate_key("ctrl+a")), ("type", "hello"),
             ("key", translate_key("return")), ("scroll", "down")],
        )
        self.assertNotIn(("capture", "vision", 10), s.calls)
        self.assertEqual([c for c in s.calls if c[0] == "arm"], [("arm", 100, 10)] * 4)

    def test_unknown_window_is_not_reprobed_for_every_key(self):
        s = armed(Fake(self.apps))
        s.b.capture = failing_capture(s)
        for _ in range(3):
            s.act({"action": "key", "key": "return"}, 0)
        self.assertEqual([c for c in s.calls if c[0] == "capture"], [("capture", "ax", 10)])

    def test_arming_keeps_focus_verification(self):
        s = armed(Fake(self.apps))
        s.expected = "20"  # the verified target is not the frontmost window
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act({"action": "type", "text": "x"}, 0)
        self.assertNotIn("type", [c[0] for c in s.calls])
        self.assertNotIn("arm", [c[0] for c in s.calls])

    def test_focus_change_after_arming_refuses_before_input(self):
        s = Fake(self.apps)

        def arm(t):
            s.calls.append(("arm", t["pid"], t["window_id"]))
            s.wins[1]["z_index"] = 9  # another window takes focus right after arming

        s.b._set_active_target = arm
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act({"action": "key", "key": "return"}, 0)
        self.assertNotIn("key", [c[0] for c in s.calls])

    def test_backend_without_target_setter_still_captures(self):
        s = Fake(self.apps)
        s.act({"action": "key", "key": "return"}, 0)
        self.assertIn(("capture", "vision", 10), s.calls)

    def test_real_backend_routes_key_to_armed_window_without_screenshot(self):
        b = CuaDriverBackend.__new__(CuaDriverBackend)
        b._clear_active_target()
        sent = []
        b._session = SimpleNamespace(
            supports_input_property=lambda tool, prop: True,
            _has_tool=lambda name: True,
            call_tool=mock.Mock(side_effect=AssertionError("capture tool called")),
        )
        b._action = lambda name, args, **k: (sent.append((name, args)), SimpleNamespace(ok=True))[1]
        s = Fake(self.apps)
        b.list_windows = s.b.list_windows  # window snapshots stay faked
        s.b = b
        s.embedded_terminal = lambda wid, pid: None  # isolate the dispatch path
        s.act({"action": "key", "key": "return"}, 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0][1]["pid"], sent[0][1]["window_id"]), (100, 10))
        self.assertEqual(sent[0][1]["delivery_mode"], "foreground")


class User32:
    def __init__(self, fg):
        self.fg = fg

    def GetForegroundWindow(self):
        return self.fg[0]

    def GetWindowThreadProcessId(self, hwnd, out):
        out._obj.value = self.fg[1]
        return 1


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class WindowsDirectInput(unittest.TestCase):
    """The Windows trace: the driver cannot resolve the live foreground HWND at all."""

    def setUp(self):
        self.apps = [win(10, 100, "Notes.txt", z=5), win(20, 200, "Calculator", z=4)]
        self.fg = [10, 100]
        self.sent = []
        self.inject = lambda events: (self.sent.append(list(events)), len(events))[1]
        for target, value in (
            ("sys.platform", "win32"),
            ("apps.desktop.scripts.windwalker_win32._foreground_user", lambda: User32(self.fg)),
            ("apps.desktop.scripts.windwalker_win32._inject", lambda e: self.inject(e)),
            ("apps.desktop.scripts.windwalker_win32.replace_selection", lambda *a, **k: False),
        ):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def screen(self):
        s = armed(Fake(self.apps))
        s.b.capture = failing_capture(s)
        unreachable = mock.Mock(side_effect=AssertionError("driver window lookup used"))
        s.b.key = s.b.type_text = unreachable
        return s

    def test_keys_and_text_reach_verified_foreground_without_driver_lookup(self):
        s = self.screen()
        s.act({"action": "key", "key": "ctrl+a"}, 0)
        s.act({"action": "type", "text": "hi é"}, 0)
        s.act({"action": "key", "key": "return"}, 0)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual([e[0] for e in self.sent[0]], [0x11, 0x41, 0x41, 0x11])
        self.assertEqual(self.sent[1], w32.unicode_events("hi é"))
        self.assertEqual([e[0] for e in self.sent[2]], win_vks("return") * 2)

    def test_foreground_switch_before_send_refuses_with_nothing_sent(self):
        s = self.screen()
        real = s.arm_target

        def arm_then_switch(wid, pid):
            real(wid, pid)
            self.fg[:] = [20, 200]  # OS foreground moves; the window snapshot still says 10

        s.arm_target = arm_then_switch
        for op in ({"action": "type", "text": "secret"}, {"action": "key", "key": "return"}):
            with self.assertRaisesRegex(ValueError, "Focus changed"):
                s.act(op, 0)
        self.assertEqual(self.sent, [])

    def test_stop_between_check_and_send_refuses(self):
        def stopped():
            raise ValueError("Stopped")

        with self.assertRaisesRegex(ValueError, "Stopped"):
            w32.type_unicode(10, 100, "x", stopped, user=User32(self.fg), inject=self.inject)
        self.assertEqual(self.sent, [])

    def test_partial_batches_are_uncertain_and_never_leave_modifiers_held(self):
        user = User32(self.fg)
        with self.assertRaisesRegex(ValueError, "Typing not confirmed"):
            w32.type_unicode(10, 100, "abc", lambda: None, user=user, inject=lambda e: 3)
        calls = []

        def short(events):
            calls.append(list(events))
            return 2 if len(calls) == 1 else len(events)  # ctrl and shift went down, then stopped

        with self.assertRaises(ValueError):
            w32.send_chord(10, 100, win_vks("ctrl+shift+s"), lambda: None, user=user, inject=short)
        self.assertEqual(calls[1], [(0x10, 0, 0x0002), (0x11, 0, 0x0002)])
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            w32.send_chord(10, 999, win_vks("return"), lambda: None, user=user, inject=short)

    def test_surrogate_pairs_stay_paired(self):
        events = w32.unicode_events("a😀")
        self.assertEqual([e[1] for e in events], [0x61, 0x61, 0xD83D, 0xD83D, 0xDE00, 0xDE00])


if __name__ == "__main__":
    unittest.main()

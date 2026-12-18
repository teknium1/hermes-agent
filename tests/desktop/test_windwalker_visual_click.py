"""Windows visual-first point clicks for Windwalker. Display-free: TryCUA and Win32 are faked.

The physical click is cua-driver's ``click`` with ``scope:"desktop"`` and no pid/window_id, whose
x/y are true physical screen pixels (the ``get_screen_size`` space). Accessibility data is optional;
focus and native window geometry decide whether the point may be clicked.
"""

import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from apps.desktop.scripts import windwalker_native as native
from apps.desktop.scripts import windwalker_win32 as api
from apps.desktop.scripts.windwalker_native import preflight

from tests.desktop.test_windwalker_native import OWNER, Fake, Session, el, win

RECT = (0, 0, 1000, 500)  # window 10 covers the whole primary display in physical pixels


class Driver(Session):
    def __init__(self, scope=True, **kw):
        super().__init__(**kw)
        self.scope = scope

    def supports_input_property(self, tool, prop):
        if prop == "scope":
            return self.scope and tool == "click"
        return super().supports_input_property(tool, prop)


class WinFake(Fake):
    def __init__(self, windows, elements=(), *, scope=True, click_error=None):
        super().__init__(windows, elements)
        self.b._session = Driver(scope=scope)
        self.click_error = click_error
        screen_size = self.b.call_tool

        def call_tool(name, args, timeout=0):
            if name != "click":
                return screen_size(name, args, timeout)
            self.calls.append(("point", args["x"], args["y"], args["count"], args["scope"], tuple(sorted(args))))
            if self.click_error is not None:
                raise self.click_error
            return {"content": [{"type": "text", "text": "ok"}]}

        self.b.call_tool = call_tool
        self.focused = lambda: {"pid": 100, "window_id": 10}

    def points(self):
        return [c for c in self.calls if c[0] == "point"]


def owner(window_id=10, pid=100, root_owner=None, foreground=10):
    return {"window_id": window_id, "pid": pid, "root_owner": root_owner or window_id, "foreground": foreground}


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class VisualClick(unittest.TestCase):
    def setUp(self):
        self.apps = [win(10, 100, "Paint canvas", z=5), win(20, 200, "Calculator", z=4)]
        self.hit = owner()
        self.geometry = (100, RECT)
        patches = [
            mock.patch.object(native, "sys", SimpleNamespace(platform="win32")),
            mock.patch.object(api, "point_owner", side_effect=lambda x, y: dict(self.hit)),
            mock.patch.object(api, "window_geometry", side_effect=lambda wid: self.geometry),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def failing_som(s, exc):
        # Screen frames still work; only the accessibility walk fails.
        def capture(mode, **k):
            if mode == "vision":
                return s.capture(mode, **k)
            raise exc

        return capture

    def seeded(self, *a, **k):
        s = WinFake(self.apps, *a, **k)
        s.seed()
        return s

    def test_entry_click_recovers_a_missed_field_not_a_button(self):
        from apps.desktop.scripts.windwalker_intent import dispatch_copy
        box = el(1, 360, 230, 200, 32)
        box.role = "Edit"
        s = self.seeded([box, el(2, 560, 230, 100, 32)])
        click = {"action": "click", "x": 460, "y": 332}
        op = dispatch_copy([click, {"action": "key", "key": "ctrl+a"},
                            {"action": "type", "text": "test"}], 0)
        s.act(op, 0)
        self.assertEqual(s.points()[0][1:3], (460, 246))
        self.assertTrue(op.edit_hit)
        self.assertEqual(click["y"], 332)

    def test_empty_accessibility_tree_still_clicks_the_physical_point(self):
        s = self.seeded([])
        s.act({"action": "click", "x": 500, "y": 500}, 0)
        # 0..1000 maps to get_screen_size physical pixels (1000x500), never screenshot pixels (2000x1000).
        self.assertEqual(s.points(), [("point", 500, 250, 1, "desktop", ("button", "count", "scope", "x", "y"))])
        self.assertFalse([c for c in s.calls if c[0] == "click"])  # no element route, no replay
        self.assertEqual(s.expected, "10")
        s.seed()
        s.act({"action": "double_click", "x": 100, "y": 900}, 0)
        self.assertEqual(s.points()[-1][1:4], (100, 450, 2))

    def test_accessibility_failure_or_container_hit_does_not_block(self):
        s = self.seeded([])
        s.b.capture = self.failing_som(s, TimeoutError("hung provider"))
        s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertEqual(len(s.points()), 1)
        document = el(1, 0, 0, 1000, 500)
        document.role = "Document"
        s = self.seeded([document, el(2, 400, 200, 200, 100), el(3, 450, 150, 200, 200)])
        s.act({"action": "click", "x": 500, "y": 500}, 0)  # overlapping elements: the point still decides
        self.assertEqual(len(s.points()), 1)

    def test_protected_element_under_point_is_refused(self):
        terminal = el(1, 450, 200, 100, 100)
        terminal.role, terminal.label = "Terminal", "bash"
        for element in (terminal, el(2, 450, 200, 100, 100, wid=99, pid=999)):
            s = self.seeded([element])
            with self.assertRaisesRegex(ValueError, "Protected control"):
                s.act({"action": "click", "x": 500, "y": 500}, 0)
            self.assertFalse(s.points())

    def test_covered_point_is_refused(self):
        for hit in (owner(window_id=77, pid=int(OWNER)), owner(window_id=20, pid=200)):
            self.hit = hit
            s = self.seeded([])
            with self.assertRaisesRegex(ValueError, "Target covered"):
                s.act({"action": "click", "x": 500, "y": 500}, 0)
            self.assertFalse(s.points())

    def test_same_app_popup_may_take_the_click_but_not_a_protected_one(self):
        self.hit = owner(window_id=11, root_owner=10)
        s = self.seeded([])
        with mock.patch.object(api, "send_click", return_value=True) as direct:
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertEqual(direct.call_count, 1)  # into the popup, never the driver's activating click
        self.assertFalse(s.points())
        self.apps.append(win(11, 100, "Enter password", z=6))
        s = WinFake(self.apps)
        s.focused = lambda: {"pid": 100, "window_id": 10}
        s.shots, s.recent = [(time.monotonic(), s.screen, ())], [s.screen]
        s.grab()
        with self.assertRaisesRegex(ValueError, "Target covered"):
            s.point_guard(10, 100, 500, 250)

    def test_focus_and_geometry_guards(self):
        self.hit = owner(foreground=20)
        s = self.seeded([])
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.hit = owner()
        s = self.seeded([])
        self.geometry = (100, (0, 0, 400, 500))  # window shrank: point now outside it
        with self.assertRaisesRegex(ValueError, "Outside focused window"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.geometry = (100, RECT)
        s = self.seeded([])
        self.geometry = (100, (10, 0, 1000, 500))  # moved since the model's frame
        with self.assertRaisesRegex(ValueError, "Target changed"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertFalse(s.points())

    def test_stale_or_unexpected_window_still_refused(self):
        s = WinFake(self.apps)
        with self.assertRaisesRegex(ValueError, "No current frame"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        s.seed()
        s.expected = "20"
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertFalse(s.points())

    def test_point_hidden_by_a_label_is_refused(self):
        s = self.seeded([])
        s.shots = [(time.monotonic(), s.last, ((time.monotonic(), 500, 500),))]
        with self.assertRaisesRegex(ValueError, "Target changed"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertFalse(s.points())

    def test_label_mask_uses_the_primary_display_dpi_on_windows(self):
        # Electron sizes labels in DIPs of the primary display; the worker maps clicks in physical
        # pixels. At 150% a label covers 1.5x the physical area, so a point the model could not see
        # under its lower part must still refuse.
        op = {"action": "click", "x": 600, "y": 900}
        with mock.patch.object(api, "primary_scale", create=True, return_value=1.5):
            s = self.seeded([])
            s.shots = [(time.monotonic(), s.last, ((time.monotonic(), 500, 500),))]
            with self.assertRaisesRegex(ValueError, "Target changed"):
                s.act(dict(op), 0)
            self.assertFalse(s.points())
        # 100% (or the scale is unknown): the same point outside the label still clicks.
        for scale in (1.0, OSError("no shcore")):
            with mock.patch.object(api, "primary_scale", create=True, side_effect=scale if isinstance(scale, Exception) else lambda: scale):
                s = self.seeded([])
                s.shots = [(time.monotonic(), s.last, ((time.monotonic(), 500, 500),))]
                s.act(dict(op), 0)
                self.assertEqual(len(s.points()), 1)

    def test_driver_error_is_not_retried_through_another_route(self):
        s = self.seeded([el(1, 450, 200, 100, 100)], click_error=RuntimeError("desktop_scope_disabled"))
        with self.assertRaisesRegex(ValueError, "Input unavailable"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertEqual(len(s.points()), 1)
        self.assertFalse([c for c in s.calls if c[0] == "click"])

    def test_driver_without_desktop_scope_keeps_the_element_route(self):
        s = self.seeded([el(3, 480, 240, 40, 20)], scope=False)
        s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertIn(("click", 3, 1, "foreground"), s.calls)
        self.assertFalse(s.points())

    def test_control_context_needs_no_accessibility_but_checks_the_point(self):
        s = self.seeded([])
        s.b.capture = self.failing_som(s, RuntimeError("no UIA provider"))
        self.assertEqual(s.control_context({"action": "click", "x": 500, "y": 500}), ((10, 100), "Paint canvas", ""))
        self.hit = owner(window_id=20, pid=200)
        with self.assertRaisesRegex(ValueError, "Target covered"):
            s.control_context({"action": "click", "x": 500, "y": 500})
        # Keys are not positional.
        self.assertEqual(s.control_context({"action": "key", "key": "return"})[0], (10, 100))

    def test_frame_without_known_focus_never_inherits_an_older_frames_geometry(self):
        # A freed frame's address is reused by the next one; geometry must belong to the frame
        # object, not its id(), or a protected-focus frame reports another frame's window box.
        s = self.seeded([])
        known = s.current

        def protected():
            raise ValueError("Protected window")

        for _ in range(50):
            s.current = known
            s.seed()
            self.assertEqual(s.frame_geometry(), (10, RECT))
            s.shots = s.recent = []
            s.current = protected
            _, image, active = s.private_frame()
            s.shots, s.recent = [(time.monotonic(), image, ())], [image]
            self.assertIsNone(s.frame_geometry())
            self.assertEqual(s.frame_focus(active), {"focus": None, "protected": True})
            self.assertIsNone(s.frame_focus("10")["focus"])
        # A later grab (e.g. the pre-click re-grab) does not move the seen frame's geometry.
        s.current = known
        s.seed()
        s.grab()
        self.assertEqual(s.frame_geometry(), (10, RECT))
        self.assertIsNone(s.frame_focus("10")["focus"])  # the new grab recorded no focus


class VisualPreflight(unittest.TestCase):
    def test_windows_reports_point_clicks_only_with_desktop_scope(self):
        r = preflight(SimpleNamespace(_session=Driver()), "win32", {}, {"ready": True})
        self.assertTrue(r["supported"], r)
        self.assertTrue(r["capabilities"]["coordinate_click"])
        self.assertIn("physical screen points", r["gaps"][0])
        r = preflight(SimpleNamespace(_session=Driver(scope=False)), "win32", {}, {"ready": True})
        self.assertFalse(r["capabilities"]["coordinate_click"])
        r = preflight(SimpleNamespace(_session=Driver()), "darwin", {}, {"ready": True, "accessibility": True, "screen_recording": True})
        self.assertFalse(r["capabilities"]["coordinate_click"])


if __name__ == "__main__":
    unittest.main()

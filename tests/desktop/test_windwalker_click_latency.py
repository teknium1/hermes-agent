"""Windows physical-click hot path: no redundant full-screen grab per click.

A 4K full-screen capture costs 500-700 ms on Windows. The batch path already captures a fresh
frame in ``refresh_target`` (``private_frame``) immediately before ``visual_click``; grabbing again
inside ``visual_click`` doubled the cost while only re-checking the display size, which a cheap
``get_screen_size`` call still does. Every other guard (focus, geometry, cover, protected control)
still runs on each click.
"""

import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from apps.desktop.scripts import windwalker_native as native
from apps.desktop.scripts import windwalker_win32 as api

from tests.desktop.test_windwalker_native import OWNER, win
from tests.desktop.test_windwalker_visual_click import RECT, WinFake, owner

CLICK = {"action": "click", "x": 500, "y": 500}


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class ClickLatency(unittest.TestCase):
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

    def seeded(self, elements=()):
        s = WinFake(self.apps, elements)
        s.seed()  # what refresh_target does right before the click step
        del s.calls[:]
        return s

    @staticmethod
    def captures(s, *modes):
        return [c for c in s.calls if c[0] == "capture" and c[1] in modes]

    def test_click_reuses_the_frame_refresh_target_just_captured(self):
        s = self.seeded()
        s.act(dict(CLICK), 0)
        self.assertEqual(len(s.points()), 1)
        self.assertEqual(self.captures(s, "vision"), [])  # no second 4K grab

    def test_only_this_click_can_consume_its_recent_risk_read_once(self):
        for case in ("same", "other", "stale", "input", "empty"):
            with self.subTest(case=case):
                s = self.seeded()
                op = dict(CLICK)
                button = SimpleNamespace(bounds=(450, 220, 100, 60), label="Next", role="Button", pid=100, window_id=10)
                original = s.b.capture
                s.b.capture = lambda mode, **kw: (SimpleNamespace(elements=[] if case == "empty" else [button])
                                                 if mode == "ax" else original(mode, **kw))
                s.control_context(op)
                if case == "stale":
                    at, key, result = s._ax_last
                    s._ax_last = (at - 2, key, result)
                if case == "input":
                    s.acted_at = time.monotonic()
                    s.seed()
                s.act(dict(op) if case == "other" else op, 0)
                self.assertEqual(len(self.captures(s, "som")), int(case != "same"))
                self.assertEqual(len(s.points()), 1)
                if case == "same":
                    s.seed()
                    s.act(op, 0)
                    self.assertEqual(len(self.captures(s, "som")), 1)

    def test_display_change_after_the_fresh_frame_is_still_refused(self):
        s = self.seeded()
        s.logical = (1200, 500)  # resolution changed between the frame and the click
        with self.assertRaisesRegex(ValueError, "Display changed"):
            s.act(dict(CLICK), 0)
        self.assertFalse(s.points())

    def test_stale_grab_is_recaptured_before_the_click(self):
        s = self.seeded()
        s._grabbed_at -= 30  # older than the reuse window
        s.shots = [(time.monotonic(), s.last, ())]  # the model's frame itself is still fresh
        s.recent = [s.last]
        s.act(dict(CLICK), 0)
        self.assertEqual(len(self.captures(s, "vision")), 1)
        self.assertEqual(len(s.points()), 1)

    def test_grab_after_input_is_never_reused(self):
        s = self.seeded()
        s.act(dict(CLICK), 0)
        s.shots = [(time.monotonic(), s.last, ())]  # new model frame, but no new grab
        s.recent = [s.last]
        del s.calls[:]
        s.act(dict(CLICK), 0)
        self.assertEqual(len(self.captures(s, "vision")), 1)


if __name__ == "__main__":
    unittest.main()

"""Windows primary-display fast capture: GDI pixels replace the driver's PNG round trip.

Display-free: the GDI seam is faked; pixel conversion is exercised on synthetic bytes."""

import base64
import os
import time
import unittest
from unittest import mock

from PIL import Image

from apps.desktop.scripts import windwalker_native as native
from apps.desktop.scripts.windwalker_win32 import bgrx_image

from tests.desktop.test_windwalker_native import OWNER, Fake, win

UHD = (3840, 2160)


class FastFake(Fake):
    def __init__(self, *a, fast=UHD, **k):
        super().__init__(*a, **k)
        self.logical = fast
        self.screen = Image.new("RGB", fast, "white")
        self.fast = Image.new("RGB", fast, "navy") if fast else None
        self.fast_calls = 0
        self.size_calls = 0
        tool = self.b.call_tool

        def call_tool(name, args, timeout=0):
            self.size_calls += name == "get_screen_size"
            return tool(name, args, timeout)

        self.b.call_tool = call_tool

    def fast_capture(self):
        self.fast_calls += 1
        if isinstance(self.fast, Exception):
            raise self.fast
        return self.fast


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class FastCapture(unittest.TestCase):
    def setUp(self):
        self.apps = [win(10, 100, "Notes.txt", z=5), win(20, 200, "Calculator", z=4)]

    def patched(self, s, size=None):
        return mock.patch.multiple(
            native,
            _fast_capture=s.fast_capture,
            _fast_size=lambda: size or (s.fast.size if isinstance(s.fast, Image.Image) else None),
        )

    def test_bgrx_conversion_keeps_channel_order_and_stride(self):
        # Two pixels, stride padded to 12 bytes per row; BGRX -> RGB.
        raw = bytes([1, 2, 3, 0, 4, 5, 6, 0, 9, 9, 9, 9]) * 2
        im = bgrx_image(raw, 2, 2, stride=12)
        self.assertEqual(im.mode, "RGB")
        self.assertEqual(im.getpixel((0, 0)), (3, 2, 1))
        self.assertEqual(im.getpixel((1, 1)), (6, 5, 4))

    def test_target_frame_skips_encoding_but_not_focus_checks(self):
        s = FastFake(self.apps)
        with self.patched(s), mock.patch.object(Image.Image, "save", side_effect=AssertionError("encoded")):
            data, image, active = s.target_frame()
            self.assertEqual((data, active), ("", "10"))
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 128))

    def test_fast_path_skips_driver_png_and_keeps_native_detail(self):
        s = FastFake(self.apps)
        with self.patched(s):
            data, active = s.seed()
        self.assertEqual(active, "10")
        self.assertNotIn("capture", [c[0] for c in s.calls])  # no driver PNG round trip
        self.assertEqual(s.size, UHD)
        self.assertEqual(s.native_size, UHD)
        self.assertEqual(s.last.size, (1600, 900))
        self.assertEqual(s._frame_native.size, UHD)  # full-resolution detail tiles preserved
        self.assertEqual(s.last.getpixel((5, 5)), (0, 0, 128))
        self.assertTrue(base64.b64decode(data).startswith(b"\xff\xd8"))

    def test_driver_space_verified_once_then_display_checks_stay_local(self):
        s = FastFake(self.apps)
        with self.patched(s):
            s.grab()
            first = s.size_calls
            s.grab()
            s.acted_at, s._grabbed_at = 0.0, time.monotonic()
            s.recent_grab()  # reuse: re-checks the display size without a driver call
        self.assertEqual(first, 1)
        self.assertEqual(s.size_calls, 1)

    def test_resolution_change_is_refused(self):
        s = FastFake(self.apps)
        with self.patched(s):
            s.grab()
        s.acted_at, s._grabbed_at = 0.0, time.monotonic()
        with self.patched(s, size=(2560, 1440)):
            with self.assertRaisesRegex(ValueError, "Display changed"):
                s.recent_grab()
        s.fast = Image.new("RGB", (2560, 1440))
        s.logical = (2560, 1440)
        with self.patched(s):
            with self.assertRaisesRegex(ValueError, "Display changed"):
                s.grab()

    def test_mismatched_driver_space_falls_back_to_driver_for_good(self):
        # Driver geometry is the click space; pixels in another space must never be used.
        s = FastFake(self.apps)
        s.logical = (2560, 1440)  # e.g. driver reports DIPs
        s.screen = Image.new("RGB", UHD, "white")
        with self.patched(s):
            s.grab()
            s.grab()
        self.assertEqual([c[0] for c in s.calls].count("capture"), 2)
        self.assertEqual(s.fast_calls, 1)
        self.assertEqual(s.native_size, (2560, 1440))
        self.assertEqual(s.last.getpixel((5, 5)), (255, 255, 255))

    def test_gdi_failure_falls_back_per_frame(self):
        s = FastFake(self.apps)
        s.fast = OSError("BitBlt failed")  # e.g. secure desktop
        with self.patched(s, size=UHD):
            s.grab()
            self.assertEqual([c[0] for c in s.calls].count("capture"), 1)
            s.fast = Image.new("RGB", UHD, "navy")
            s.grab()
        self.assertEqual([c[0] for c in s.calls].count("capture"), 1)
        self.assertEqual(s.last.getpixel((5, 5)), (0, 0, 128))

    def test_opt_out_uses_driver(self):
        s = FastFake(self.apps)
        with self.patched(s), mock.patch.dict(os.environ, {"HUD_WINDWALKER_GDI_CAPTURE": "0"}):
            s.grab()
        self.assertEqual(s.fast_calls, 0)
        self.assertIn("capture", [c[0] for c in s.calls])

    def test_bounds_union_of_window_rect_and_dwm_frame(self):
        from apps.desktop.scripts import windwalker_win32 as w32

        def rect_fn(values, ok=True):
            def fill(_h, *args):  # GetWindowRect(h, &rect) / DwmGetWindowAttribute(h, attr, &rect, size)
                r = (args[0] if len(args) == 1 else args[1])._obj
                r.left, r.top, r.right, r.bottom = values
                return ok if len(args) == 1 else (0 if ok else 1)
            return fill

        user = mock.Mock(GetWindowRect=rect_fn((3847, 0, 5760, 1080)))
        dwm = mock.Mock(DwmGetWindowAttribute=rect_fn((3830, 0, 5750, 1080)))
        self.assertEqual(w32._bounds(user, dwm, 1), (3830, 0, 5760, 1080, True))
        dwm = mock.Mock(DwmGetWindowAttribute=rect_fn((0, 0, 0, 0), ok=False))
        self.assertEqual(w32._bounds(user, dwm, 1), (3847, 0, 5760, 1080, False))
        user = mock.Mock(GetWindowRect=rect_fn((0, 0, 1, 1), ok=False))
        with self.assertRaises(OSError):
            w32._bounds(user, dwm, 1)

    def test_benchmark_prints_timings_only(self):
        import contextlib
        import io
        import json

        from apps.desktop.scripts import windwalker_capture_bench as bench

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bench.main(["--size", "320x180", "--runs", "1"])
        result = json.loads(out.getvalue())
        self.assertIn("fast_synthetic", result["legs"])
        for leg in result["legs"].values():
            self.assertEqual(set(leg), {"median_ms", "p95_ms", "min_ms"})

    def test_non_windows_has_no_fast_path(self):
        if native.sys.platform == "win32":
            self.skipTest("Windows host")
        self.assertIsNone(native._fast_capture())
        self.assertIsNone(native._fast_size())


if __name__ == "__main__":
    unittest.main()
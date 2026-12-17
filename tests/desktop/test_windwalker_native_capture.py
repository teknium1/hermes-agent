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

    def test_target_frame_skips_encoding_but_not_privacy_or_focus_checks(self):
        s = FastFake(self.apps)
        with self.patched(s), mock.patch.object(Image.Image, "save", side_effect=AssertionError("encoded")):
            data, image, active = s.target_frame()
            self.assertEqual((data, active), ("", "10"))
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 128))
            with mock.patch.object(s, "sensitive_visible", side_effect=[False, True]):
                self.assertIsNone(s.target_frame())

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

    def test_sensitive_window_still_holds_frame(self):
        s = FastFake(self.apps + [win(40, 400, "Enter password", app="Safari", z=1)])
        with self.patched(s):
            self.assertIsNone(s.private_frame())
        self.assertEqual(s.fast_calls, 0)  # privacy check runs before any pixels are read

    # ----- sensitive windows off the primary display -------------------------
    SECRET = (40, 400)  # hwnd, pid of a password manager window

    def geo(self, wid, pid, title, bounds, app="App", framed=True, owner=None):
        return dict(window_id=wid, pid=pid, title=title, app_name=app, bounds=bounds,
                    framed=framed, root_owner=owner or wid)

    def desk(self, secret_bounds=(3840, 0, 5760, 1080), **k):
        """Win32 rows: two ordinary windows on the primary, the vault on a right-hand monitor."""
        return [self.geo(10, 100, "Notes.txt", (0, 0, 800, 600)),
                self.geo(20, 200, "Calculator", (900, 0, 1300, 600)),
                self.geo(*self.SECRET, "Vault - KeePass", secret_bounds, app="KeePass.exe", **k)]

    def off_primary(self, rows, primary=UHD, extra=()):
        """A FastFake whose driver list shows the vault, plus a scripted snapshot seam."""
        s = FastFake(self.apps + [win(*self.SECRET, "Vault - KeePass", app="KeePass.exe", z=1)] + list(extra))
        seq = rows if callable(rows) else (lambda n: rows)
        s.snaps = 0

        def snapshot():
            s.snaps += 1
            got = seq(s.snaps)
            if isinstance(got, Exception):
                raise got
            return primary, got

        return s, mock.patch.object(native, "_window_snapshot", snapshot)

    def test_off_primary_vault_shares_gdi_frame(self):
        for bounds in ((3840, 0, 5760, 1080), (-1920, 0, 0, 1080), (0, 2160, 1920, 3240)):
            with self.subTest(bounds=bounds):
                s, seam = self.off_primary(self.desk(bounds))
                with self.patched(s), seam:
                    shot = s.private_frame()
                self.assertIsNotNone(shot)
                self.assertEqual(s.fast_calls, 1)
                self.assertEqual(s.snaps, 2)  # before and after the pixels were read
                self.assertNotIn("capture", [c[0] for c in s.calls])

    def test_vault_touching_primary_holds(self):
        # One pixel of the union inside the primary display is enough to hold.
        for bounds in ((3839, 0, 5760, 1080), (-1920, 0, 1, 1080), (100, 2159, 900, 2500)):
            with self.subTest(bounds=bounds):
                s, seam = self.off_primary(self.desk(bounds))
                with self.patched(s), seam:
                    self.assertIsNone(s.private_frame())
                self.assertEqual(s.fast_calls, 0)

    def test_missing_dwm_frame_holds(self):
        s, seam = self.off_primary(self.desk(framed=False))
        with self.patched(s), seam:
            self.assertIsNone(s.private_frame())
        self.assertEqual(s.fast_calls, 0)

    def test_driver_fallback_never_exempts(self):
        cases = {
            "gdi_error": lambda s: setattr(s, "fast", OSError("BitBlt failed")),
            "gdi_none": lambda s: setattr(s, "fast", None),
            "driver_space_mismatch": lambda s: setattr(s, "logical", (2560, 1440)),
            "disabled": lambda s: setattr(s, "_fast_off", True),
        }
        for name, breaker in cases.items():
            with self.subTest(name):
                s, seam = self.off_primary(self.desk())
                breaker(s)
                with self.patched(s, size=UHD), seam:
                    self.assertIsNone(s.private_frame())
                self.assertNotIn("capture", [c[0] for c in s.calls])  # no driver pixels at all
        s, seam = self.off_primary(self.desk())
        with self.patched(s), seam, mock.patch.dict(os.environ, {"HUD_WINDWALKER_GDI_CAPTURE": "0"}):
            self.assertIsNone(s.private_frame())
        self.assertEqual((s.fast_calls, s.snaps), (0, 0))
        self.assertNotIn("capture", [c[0] for c in s.calls])

    def test_frame_must_match_snapshot_primary(self):
        s, seam = self.off_primary(self.desk(), primary=(2560, 1440))
        with self.patched(s), seam:
            self.assertIsNone(s.private_frame())

    def test_unstable_snapshot_holds(self):
        base = self.desk()
        moved = [dict(r) for r in base]
        moved[2]["bounds"] = (3000, 0, 4920, 1080)  # dragged onto the primary display mid-capture
        nudged = [dict(r) for r in base]
        nudged[0]["bounds"] = (1, 0, 801, 600)  # any visible window moving is instability too
        new = base + [self.geo(50, 500, "Paint", (0, 0, 100, 100))]
        gone = [base[0], base[2]]
        repid = [dict(r) for r in base]
        repid[1]["pid"] = 201
        retitled = [dict(r) for r in base]
        retitled[0]["title"] = "Change password"
        for name, after in {"moved": moved, "nudged": nudged, "appeared": new, "vanished": gone,
                            "pid": repid, "retitled": retitled, "error": OSError("partial walk")}.items():
            with self.subTest(name):
                s, seam = self.off_primary(lambda n, after=after: base if n == 1 else after)
                with self.patched(s), seam:
                    self.assertIsNone(s.private_frame())
                self.assertEqual(s.fast_calls, 1)
                self.assertIsNone(s._frame_native)

    def test_snapshot_failure_holds(self):
        s, seam = self.off_primary(lambda n: OSError("Window discovery incomplete"))
        with self.patched(s), seam:
            self.assertIsNone(s.private_frame())
        self.assertEqual(s.fast_calls, 0)

    def test_vault_process_windows_on_primary_hold(self):
        # A same-process popup or a window the vault owns can show secrets without a telling title.
        same_pid = self.desk() + [self.geo(41, 400, "", (100, 100, 400, 140), app="KeePass.exe")]
        owned = self.desk() + [self.geo(60, 600, "Tooltip", (100, 100, 400, 140), owner=40)]
        for rows in (same_pid, owned):
            s, seam = self.off_primary(rows)
            with self.patched(s), seam:
                self.assertIsNone(s.private_frame())

    def test_driver_listed_sensitive_window_must_be_located(self):
        unlisted = [r for r in self.desk() if r["window_id"] != 40]
        other_pid = [dict(r, pid=401) if r["window_id"] == 40 else r for r in self.desk()]
        for rows in (unlisted, other_pid):
            s, seam = self.off_primary(rows)
            with self.patched(s), seam:
                self.assertIsNone(s.private_frame())
            self.assertEqual(s.fast_calls, 0)

    def test_sensitive_window_on_primary_still_holds_with_one_off_display(self):
        rows = self.desk() + [self.geo(70, 700, "Sign in to GitHub", (0, 0, 600, 400))]
        s, seam = self.off_primary(rows, extra=[win(70, 700, "Sign in to GitHub", z=2)])
        with self.patched(s), seam:
            self.assertIsNone(s.private_frame())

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
        self.assertFalse(native._outside((3830, 0, 5760, 1080), UHD))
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

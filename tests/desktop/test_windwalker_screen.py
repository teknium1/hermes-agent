"""Display-free tests for the Windwalker DesktopScreen mixin (all X11/driver calls faked)."""

import asyncio
import base64
import io
import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from apps.desktop.scripts.windwalker_screen import (
    DesktopScreen,
    label_rect,
    number,
    safe_text,
    terminal_control,
)

OWNER = "999"
W, H = 1000, 500


def row(wid, pid, x, y, w, h, cls, title, desk="0"):
    return f"0x{wid:08x} {desk} {pid} {x} {y} {w} {h} {cls} host {title}"


def png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


class Fake(DesktopScreen):
    def __init__(
        self, rows, stack, hidden=(), active=0x10, transient=None, screen=None
    ):
        self.rows, self.stack, self.hidden = rows, stack, set(hidden)
        self.active_wid, self.transient = active, transient or {}
        self.calls = []
        self.screen = screen or Image.new("RGB", (W, H), "white")
        self.runtime = SimpleNamespace(
            xd=self.xd,
            log=lambda *a, **k: None,
            emit=lambda *a: self.calls.append(("emit",) + a),
            ops=[
                "label",
                "clear",
                "focus",
                "click",
                "double_click",
                "type",
                "key",
                "scroll",
            ],
            keys=["return", "ctrl+a"],
        )
        self.b = SimpleNamespace(
            capture=self.capture,
            type_text=lambda t, **k: self.ok(("type", t)),
            key=lambda k_, **k: self.ok(("key", k_)),
            scroll=lambda **k: self.ok(("scroll",)),
            bring_to_front=lambda **k: self.ok(
                ("front", k["window_id"]), activate=k["window_id"]
            ),
        )
        self.paused, self.epoch, self.stop = False, 0, asyncio.Event()
        self.recent, self.shots, self.expected, self.acted_at = [], [], str(active), 0.0
        self.approval_pending = False

    def ok(self, call, activate=None):
        self.calls.append(call)
        if activate:
            self.active_wid = activate
        return SimpleNamespace(ok=True)

    def capture(self, **k):
        self.calls.append(("capture", k.get("window_id")))
        return SimpleNamespace(png_b64=png(self.screen))

    def xd(self, *args):
        if args[0] == "getactivewindow":
            return str(self.active_wid)
        if args[0] == "getdisplaygeometry":
            return f"{W} {H}"
        self.calls.append(("xd",) + args)
        if args[0] == "windowactivate":
            self.active_wid = int(args[2])
        return ""

    def run_cmd(self, *argv):
        if argv[0] == "xrandr":
            return f"Screen 0: current {W} x {H}, maximum 32767 x 32767\nA connected primary {W}x{H}+0+0"
        if argv[0] == "wmctrl":
            return "\n".join(self.rows) + "\n"
        if argv[:2] == ("xprop", "-root"):
            if argv[2] == "_NET_CURRENT_DESKTOP":
                return "_NET_CURRENT_DESKTOP(CARDINAL) = 0\n"
            return (
                "_NET_CLIENT_LIST_STACKING(WINDOW): window id # "
                + ", ".join(hex(s) for s in self.stack)
                + "\n"
            )
        wid = int(str(argv[2]))
        out = [
            "_NET_WM_STATE(ATOM) = "
            + ("_NET_WM_STATE_HIDDEN" if wid in self.hidden else "")
        ]
        if wid in self.transient:
            out.append(
                f"WM_TRANSIENT_FOR(WINDOW): window id # {hex(self.transient[wid])}"
            )
        else:
            out.append("WM_TRANSIENT_FOR:  not found.")
        out.append(
            '_NET_WM_PID(CARDINAL) = 100\n_NET_WM_NAME(UTF8_STRING) = "Open File"\nWM_CLASS(STRING) = "gedit", "Gedit"'
        )
        return "\n".join(out)

    def see(self, age=0.1):
        self.grab()
        self.shots = [
            (time.monotonic() - age, self.last, tuple(getattr(self, "labels", [])))
        ]
        self.recent = [self.last]


EDITOR = row(0x10, 100, 0, 0, 1000, 500, "gedit.Gedit", "Notes.txt - gedit")
TERM = row(0x20, 200, 0, 0, 500, 500, "xterm.XTerm", "bash")
CALC = row(0x30, 300, 600, 0, 400, 500, "calc.Calc", "Calculator")


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class Screen(unittest.TestCase):
    def test_virtual_root_not_primary_and_gap_is_not_a_target(self):
        s = Fake([EDITOR], [0x10])
        original = s.run_cmd

        def query(*args):
            if args[0] == "xrandr":
                return (
                    "Screen 0: current 1000 x 500, maximum 32767 x 32767\n"
                    "A connected 500x500+0+0\nB connected primary 500x400+500+100"
                )
            return original(*args)

        s.run_cmd = query
        s.see()
        self.assertEqual(s.layout[0], (1000, 500))
        self.assertRaisesRegex(
            ValueError,
            "Outside active displays",
            s.act,
            {"action": "click", "x": 750, "y": 50},
            0,
        )
        s.act({"action": "click", "x": 750, "y": 500}, 0)

    def test_terminal_redacted_without_stopping_other_windows(self):
        s = Fake([EDITOR, TERM], [0x10, 0x20])
        s.screen.paste((250, 250, 250), (0, 0, W, H))
        encoded, _, _ = s.private_frame()
        frame = Image.open(io.BytesIO(base64.b64decode(encoded)))
        self.assertLess(max(frame.getpixel((100, 100))), 40)
        self.assertGreater(min(frame.getpixel((800, 100))), 230)

    def test_near_miss_requires_named_button_in_same_window(self):
        s = Fake([EDITOR], [0x10])
        s.size = (W, H)
        s._heard = "Click the blue button."
        button = SimpleNamespace(
            role="push button", label="Blue", bounds=(200, 200, 100, 60)
        )
        op = {"action": "click", "x": 180, "y": 460}
        self.assertEqual(s.align_control(op, [button], 16, 180, 230), (250, 230))
        self.assertRaisesRegex(
            ValueError, "covered", s.align_control, op, [button], 32, 180, 230
        )
        self.assertEqual(
            s.align_control(op, [button, button], 16, 180, 230), (180, 230)
        )

    def test_hidpi_label_mask_covers_whole_label(self):
        # A 352x172 pt label on a 2x capture covers 704x344 image pixels; the mask must too.
        l, t, r, b = label_rect(500, 500, (2000, 1000), scale=2.0)
        self.assertGreaterEqual(r - l, 704)
        self.assertGreaterEqual(b - t, 344)
        self.assertEqual(label_rect(500, 500, (2000, 1000)), label_rect(500, 500, (2000, 1000), 1.0))

    def test_terminal_control_needs_terminal_role_or_text_input(self):
        def e(label, role):
            return SimpleNamespace(label=label, role=role)

        self.assertTrue(terminal_control(e("Terminal 1, bash", "AXTextArea")))
        self.assertTrue(terminal_control(e("", "terminal")))
        self.assertTrue(terminal_control(e("Debug Console", "edit")))
        self.assertFalse(terminal_control(e("Cloud Console", "AXLink")))
        self.assertFalse(terminal_control(e("New Terminal", "menu item")))
        self.assertFalse(terminal_control(e("Message", "AXTextArea")))

    def test_coordinates_clamped_inclusive(self):
        self.assertEqual(number(1000), 1000)
        self.assertEqual(number(500.0), 500)
        for bad in (True, -1, 1001, 1.5, "5", None, float("nan")):
            self.assertRaises(ValueError, number, bad)
        s = Fake([EDITOR], [0x10])
        s.size = (W, H)
        self.assertEqual(s.point({"x": 1000, "y": 1000}, (W, H)), (W - 1, H - 1))
        self.assertEqual(s.point({"x": 0, "y": 0}, (W, H)), (0, 0))

    def test_plus_at_allowed_formulas_blocked(self):
        for ok in (
            "+1 555 0100",
            "john@example.com",
            "@alice",
            "-5+3*2",
            "2+2",
            "C++ notes",
            "A complete sentence. " * 20,
        ):
            self.assertEqual(safe_text(ok), ok)
        for bad in (
            "=1+1",
            " =A1",
            '+HYPERLINK("x")',
            "@SUM(A1:A2)",
            "-cmd|' /c calc'!A0",
            "+Sheet2!A1",
            "a\nb",
            "",
            "x" * 4097,
        ):
            self.assertRaises(ValueError, safe_text, bad)

    def test_validate_raises_not_asserts(self):
        s = Fake([EDITOR], [0x10])
        for op in (
            {"action": "nope"},
            {"action": "click", "x": 5},
            {"action": "key", "key": "alt+f4; xdotool key super"},
            {"action": "key", "key": "ctrl+shift"},
            {"action": "type", "text": "=2"},
            {"action": "scroll", "direction": "left"},
            "x",
        ):
            self.assertRaises(ValueError, s.validate, op)
        s.validate({"action": "click", "x": 1000, "y": 0})

    def test_protected_includes_empty_title_but_not_owner(self):
        s = Fake([], [])
        self.assertTrue(
            s.blocked(row(1, 5, 0, 0, 1, 1, "x.Y", " ").split(None, 9) + [""])
        )
        self.assertFalse(
            s.blocked(
                row(1, OWNER, 0, 0, 1, 1, "electron.Hermes", "Windwalker label").split(
                    None, 9
                )
            )
        )
        self.assertTrue(s.blocked(TERM.split(None, 9)))
        self.assertFalse(s.blocked(EDITOR.split(None, 9)))
        with mock.patch.dict(os.environ, {"HUD_OWNER_PID": ""}):
            self.assertRaises(ValueError, s.blocked, EDITOR.split(None, 9))

    def test_minimized_or_occluded_terminal_no_dead_zone(self):
        # Terminal minimised: click at its geometry reaches the editor.
        s = Fake([EDITOR, TERM], [0x10, 0x20], hidden={0x20})
        s.see()
        s.act({"action": "click", "x": 100, "y": 100}, 0)
        self.assertIn(
            ("xd", "mousemove", 100, 50, "click", "--repeat", 1, "1"), s.calls
        )
        # Terminal occluded by editor stacked above it.
        s = Fake([EDITOR, TERM], [0x20, 0x10])
        s.see()
        s.act({"action": "click", "x": 100, "y": 100}, 0)
        # Terminal on top: refused.
        s = Fake([EDITOR, TERM], [0x10, 0x20])
        s.see()
        self.assertRaisesRegex(
            ValueError,
            "Protected control",
            s.act,
            {"action": "click", "x": 100, "y": 100},
            0,
        )
        # Other desktop terminal does not block.
        s = Fake(
            [EDITOR, row(0x20, 200, 0, 0, 500, 500, "xterm.XTerm", "bash", desk="1")],
            [0x10, 0x20],
        )
        s.see()
        s.act({"action": "click", "x": 100, "y": 100}, 0)

    def test_stale_frames_fail_closed(self):
        s = Fake([EDITOR], [0x10])
        self.assertRaisesRegex(
            ValueError,
            "No current frame",
            s.act,
            {"action": "click", "x": 1, "y": 1},
            0,
        )
        s.see(age=10)
        self.assertRaisesRegex(
            ValueError, "too old", s.act, {"action": "click", "x": 1, "y": 1}, 0
        )
        s.see()
        s.act({"action": "click", "x": 1, "y": 1}, 0)
        # Second click in same batch has no post-input frame.
        self.assertRaisesRegex(
            ValueError, "predates", s.act, {"action": "click", "x": 1, "y": 1}, 0
        )
        s.see()
        s.invalidate_frames()
        self.assertRaisesRegex(
            ValueError, "predates", s.act, {"action": "click", "x": 1, "y": 1}, 0
        )

    def test_animation_does_not_invalidate_a_visible_target(self):
        s = Fake([EDITOR], [0x10])
        s.see()
        s.screen = s.screen.copy()
        s.screen.paste((0, 0, 0), (480, 230, 520, 270))
        s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertIn("mousemove", [c[1] for c in s.calls if c[0] == "xd"])

    def test_cleared_label_masked_but_hidden_target_refused(self):
        s = Fake([EDITOR], [0x10])
        s.labels = [(time.monotonic(), 100, 100)]
        l, t, r, b = label_rect(100, 100, (W, H))
        s.screen = Image.new("RGB", (W, H), "white")
        s.screen.paste(
            (10, 30, 40), (l + 6, t + 6, r - 6, b - 6)
        )  # label visible in seen frame
        s.see()
        s.screen = Image.new("RGB", (W, H), "white")  # label cleared
        # Click right of the label edge: overlap masked, rest unchanged -> allowed.
        s.act({"action": "click", "x": round((r + 20) * 1000 / W), "y": 100}, 0)
        s.see()
        s.labels = [(time.monotonic(), 100, 100)]
        s.shots = [(time.monotonic(), s.last, tuple(s.labels))]
        self.assertRaisesRegex(
            ValueError,
            "Target changed",
            s.act,
            {"action": "click", "x": 150, "y": 130},
            0,
        )

    def test_clear_labels_waits_for_ack(self):
        s = Fake([EDITOR], [0x10])

        async def go(ack):
            task = asyncio.create_task(s.clear_labels(0, timeout=0.3))
            await asyncio.sleep(0)
            if ack:
                s.labels_cleared()
            await task

        asyncio.run(go(True))
        self.assertIn(("emit", "clear", ""), s.calls)
        self.assertRaisesRegex(ValueError, "not cleared", asyncio.run, go(False))

    def test_focus_settles_and_uses_driver(self):
        s = Fake([EDITOR, CALC, TERM], [0x10, 0x30, 0x20])
        s.act({"action": "focus", "text": "calculator"}, 0)
        self.assertEqual(s.expected, str(0x30))
        self.assertIn(("front", 0x30), s.calls)
        self.assertRaisesRegex(
            ValueError, "^No window$", s.act, {"action": "focus", "text": "bash"}, 0
        )
        s.act({"action": "focus", "text": "gedit"}, 0)
        self.assertEqual(s.expected, str(0x10))
        s2 = Fake([EDITOR, CALC], [0x10, 0x30])
        s2.b.bring_to_front = lambda **k: SimpleNamespace(
            ok=True
        )  # driver claims ok, focus never lands
        with mock.patch("time.sleep"):
            self.assertRaisesRegex(
                ValueError,
                "Focus unavailable",
                s2.act,
                {"action": "focus", "text": "Calc"},
                0,
            )

    def test_transient_dialog_accepted_others_refused(self):
        s = Fake([EDITOR, CALC], [0x10, 0x30], active=0x10)
        s.active_wid = 0x55  # gedit file dialog, not in client list
        s.transient = {0x55: 0x10}
        s.act({"action": "type", "text": "notes.txt"}, 0)
        self.assertEqual(s.expected, str(0x55))
        s.active_wid, s.transient = 0x10, {}
        s.act(
            {"action": "key", "key": "return"}, 0
        )  # back to parent after dialog closes
        s.active_wid = 0x30
        self.assertRaisesRegex(
            ValueError, "Focus changed", s.act, {"action": "type", "text": "x"}, 0
        )

    def test_terminal_active_blocks_keys(self):
        s = Fake([EDITOR, TERM], [0x10, 0x20], active=0x20)
        self.assertRaisesRegex(
            ValueError, "Protected", s.act, {"action": "key", "key": "return"}, 0
        )

    def test_sensitive_window_blocks_input_and_stream(self):
        prompt = row(
            0x40, 400, 300, 100, 300, 200, "polkit.Polkit", "Authentication Required"
        )
        s = Fake([EDITOR, prompt], [0x10, 0x40])
        self.assertIsNone(s.private_frame())
        self.assertRaisesRegex(
            ValueError, "Sensitive", s.act, {"action": "key", "key": "return"}, 0
        )
        s = Fake([EDITOR, prompt], [0x10, 0x40], hidden={0x40})
        self.assertIsNotNone(
            s.private_frame()
        )  # minimised prompt does not hold sharing

    def test_approval_and_stop_guards(self):
        s = Fake([EDITOR], [0x10])
        s.approval_pending = True
        self.assertRaisesRegex(
            ValueError, "Approval", s.act, {"action": "key", "key": "return"}, 0
        )
        s.approval_pending = False
        s.epoch = 1
        self.assertRaisesRegex(
            ValueError, "Stopped", s.act, {"action": "key", "key": "return"}, 0
        )

    def test_observation_waits_for_post_input_send_not_capture(self):
        async def go():
            s = Fake([EDITOR], [0x10])
            s.lock, s.frame, s.live = asyncio.Lock(), 0, True
            entered, release = asyncio.Event(), asyncio.Event()

            async def send(**msg):
                entered.set()
                await release.wait()

            s.send = send
            s.mark(s.epoch)
            video = asyncio.create_task(s.video())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                observe = asyncio.create_task(s.observe_after_action(s.epoch))
                await asyncio.sleep(0)
                self.assertFalse(observe.done())
                release.set()
                self.assertTrue(await asyncio.wait_for(observe, 3))
                self.assertEqual(s.frame, 1)
                s.mark(s.epoch)
                self.assertFalse(await s.observe_after_action(s.epoch - 1))
            finally:
                video.cancel()
                await asyncio.gather(video, return_exceptions=True)

        asyncio.run(go())

    def test_frame_after_queued_input_waits_for_latest_settle(self):
        """A pump that woke for an earlier step and queued behind the batch lock
        must not capture the instant a later step (often a failing one) releases it."""
        from apps.desktop.scripts.windwalker_screen import POST_INPUT_SETTLE

        async def go():
            s = Fake([EDITOR], [0x10])
            s.lock, s.frame, s.live = asyncio.Lock(), 0, True
            captured, sent = [], asyncio.Event()
            real = s.private_frame

            def grab():
                captured.append(time.monotonic())
                return real()

            async def send(**msg):
                sent.set()

            s.private_frame, s.send = grab, send
            await s.lock.acquire()  # the batch holds the lock across its steps
            s.acted_at = time.monotonic() - 1  # first step (click) already settled
            video = asyncio.create_task(s.video())
            try:
                for _ in range(5):  # let the pump pass its settle check and queue on the lock
                    await asyncio.sleep(0)
                self.assertEqual(captured, [])
                s.mark(s.epoch)  # second step (type) goes out, then the batch fails
                s.lock.release()
                await asyncio.wait_for(sent.wait(), 3)
                self.assertGreaterEqual(captured[0] - s.acted_at, POST_INPUT_SETTLE - 0.005)
            finally:
                video.cancel()
                await asyncio.gather(video, return_exceptions=True)

        asyncio.run(go())

    def test_video_skips_pending_and_drops_inflight(self):
        s = Fake([EDITOR], [0x10])
        s.lock, s.frame, s.live, sent = asyncio.Lock(), 0, False, []

        async def send(**o):
            sent.append(o)

        s.send, s.pause = send, lambda st: None
        real = s.private_frame

        def racing():
            out = real()
            s.approval_pending = True  # approval arrives mid-capture
            return out

        s.private_frame = racing

        async def go():
            t = asyncio.create_task(s.video())
            async with asyncio.timeout(2):
                while not s.approval_pending:
                    await asyncio.sleep(0)
            t.cancel()

        asyncio.run(go())
        self.assertEqual(sent, [])
        self.assertEqual(s.recent, [])


if __name__ == "__main__":
    unittest.main()

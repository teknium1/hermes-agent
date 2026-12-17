"""Linux X11 typing waits until the target has dispatched the typed text (display-free)."""

import sys
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from apps.desktop.scripts import windwalker_screen as ws

WID, PID = 0x10, 42


class Seat(ws.DesktopScreen):
    frontmost = None  # set to a callable to model a native (non-X11) backend

    def __init__(self, pings):
        self.paused, self.stop, self.epoch = False, asyncio.Event(), 1
        self.sent, self.focused = [], (WID, PID)
        self.pings = list(pings)
        self.b = SimpleNamespace(type_text=self._type)

    def _type(self, text, **_):
        self.sent.append(text)
        return SimpleNamespace(ok=True)

    def current(self):
        return self.focused


def fake_ping(seat):
    def ping(wid, timeout, check):
        assert wid == WID and timeout >= 0
        check()
        step = seat.pings.pop(0)
        return step(seat) if callable(step) else step

    return ping


@unittest.skipUnless(sys.platform.startswith("linux"), "X11 window model")
class TypeDrain(unittest.TestCase):
    def test_worker_deadline_covers_driver_and_drain_for_long_input_only(self):
        from apps.desktop.scripts import windwalker as worker

        async def exercise():
            seat = Seat([])
            seat.inflight = None
            seat.act = lambda *_: None
            with mock.patch.object(asyncio, "wait_for", wraps=asyncio.wait_for) as wait:
                for op in ({"action": "type", "text": "a" * 4096}, {"action": "key", "key": "ctrl+s"}):
                    await worker.Session.step(seat, op, 1)
                self.assertGreater(wait.call_args_list[0].args[1], 21.4 + 25.5)
                self.assertEqual(wait.call_args_list[1].args[1], 10)

        asyncio.run(exercise())

    def run_type(self, seat, text="hello, мир ✓"):
        with mock.patch.object(ws, "x11_ping", fake_ping(seat)):
            return seat.type_input(text, {"delivery_mode": "foreground"}, WID, PID, 1)

    def test_fast_send_leaves_more_time_for_the_editor_without_extending_the_step(self):
        for elapsed in (1, 21):
            seat = Seat([])
            with mock.patch.object(ws.time, "monotonic", side_effect=[0, elapsed]), mock.patch.object(
                seat, "input_drained", return_value=True
            ) as drain:
                self.run_type(seat, "a" * 4096)
            budget = drain.call_args.args[2]
            self.assertGreater(elapsed + budget, 45)
            self.assertLess(elapsed + budget, 51)
            self.assertEqual(len(seat.sent), 1)

    def test_waits_until_a_prompt_answer_and_sends_text_once(self):
        seat = Seat([2.4, 0.5, 0.01])  # read-ahead answers first, then a quiet target
        r = self.run_type(seat)
        self.assertTrue(r.ok)
        self.assertEqual(seat.sent, ["hello, мир ✓"])
        self.assertEqual(seat.pings, [])

    def test_no_ping_support_keeps_plain_result(self):
        seat = Seat([None])
        self.assertTrue(self.run_type(seat).ok)

    def test_timeout_refuses_without_retyping(self):
        seat = Seat([False])
        with self.assertRaisesRegex(ValueError, "Typing not confirmed"):
            self.run_type(seat)
        self.assertEqual(len(seat.sent), 1)

    def test_stop_during_wait_cancels_without_retyping(self):
        def stopped(s):
            s.paused = True
            return s.guard(1)

        seat = Seat([stopped])
        with self.assertRaisesRegex(ValueError, "Stopped"):
            self.run_type(seat)
        self.assertEqual(len(seat.sent), 1)

    def test_focus_moved_during_wait_is_reported(self):
        def moved(s):
            s.focused = (0x99, PID)
            return 0.0

        seat = Seat([moved])
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            self.run_type(seat)
        self.assertEqual(len(seat.sent), 1)

    def test_failed_send_is_not_waited_on(self):
        seat = Seat([])
        seat.b.type_text = lambda t, **_: SimpleNamespace(ok=False)
        self.assertFalse(self.run_type(seat).ok)

    def test_native_backends_skip_the_x11_wait(self):
        seat = Seat([])
        seat.frontmost = lambda: None
        self.assertTrue(self.run_type(seat).ok)

    def test_text_is_passed_byte_exact(self):
        text = "a\\b \"q\" 'r' `t` — 日本語 " * 100
        seat = Seat([0.0])
        self.run_type(seat, text)
        self.assertEqual(seat.sent, [text])

    def test_ping_without_display_is_unaskable(self):
        with mock.patch.dict("os.environ", {"DISPLAY": ":65000"}):
            self.assertIsNone(ws.x11_ping(WID, 0.2, lambda: None))


if __name__ == "__main__":
    unittest.main()

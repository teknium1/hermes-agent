"""Stop/pause racing an input already running in the action worker thread.

The session's emergency pause and cancellation only bump ``epoch`` / set ``paused``
on the event loop; the worker thread must observe that at its last check before
dispatch, even when the frontmost re-check in between is slow.
"""

import asyncio
import os
import threading
import unittest
from unittest import mock

from tests.desktop.test_windwalker_screen import EDITOR, OWNER, Fake


class SlowFrontmost(Fake):
    """The final frontmost re-check blocks until the test lets it finish."""

    def __init__(self, *a, block_on, **k):
        super().__init__(*a, **k)
        self.block_on, self.seen_checks = block_on, 0
        self.entered, self.release = threading.Event(), threading.Event()

    def current(self):
        self.seen_checks += 1
        if self.seen_checks == self.block_on:
            self.entered.set()
            assert self.release.wait(5)
        return super().current()


def stop_mid_check(s, op, stop):
    async def go():
        worker = asyncio.ensure_future(asyncio.to_thread(s.act, op, 0))
        assert await asyncio.to_thread(s.entered.wait, 5)
        stop(s)  # arrives on the loop while the worker thread is mid-check
        s.release.set()
        with mock.patch("time.sleep"):
            return await asyncio.gather(worker, return_exceptions=True)

    return asyncio.run(go())[0]


STOPS = {
    "emergency pause": lambda s: (setattr(s, "epoch", s.epoch + 1), setattr(s, "paused", True)),
    "cancellation": lambda s: setattr(s, "epoch", s.epoch + 1),
    "session stop": lambda s: s.stop.set(),
}


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class StopRace(unittest.TestCase):
    def test_no_input_after_stop_lands_during_final_frontmost_check(self):
        ops = [
            {"action": "type", "text": "rm -rf ~"},
            {"action": "key", "key": "return"},
            {"action": "scroll", "direction": "down"},
        ]
        for op in ops:
            for why, stop in STOPS.items():
                with self.subTest(op=op["action"], stop=why):
                    s = SlowFrontmost([EDITOR], [0x10], block_on=2)
                    err = stop_mid_check(s, op, stop)
                    self.assertIsInstance(err, ValueError)
                    self.assertRegex(str(err), "Stopped")
                    sent = [c for c in s.calls if c[0] in ("type", "key", "scroll")]
                    self.assertEqual(sent, [])

    def test_control_unstopped_input_still_delivers(self):
        s = SlowFrontmost([EDITOR], [0x10], block_on=2)
        err = stop_mid_check(s, {"action": "type", "text": "hi"}, lambda s: None)
        self.assertIsNone(err)
        self.assertIn(("type", "hi"), s.calls)


if __name__ == "__main__":
    unittest.main()

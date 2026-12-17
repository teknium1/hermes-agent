"""A batch refused before any input may be corrected once; uncertain ones may not.

Trace: focus on a nonexistent title, then ctrl+a/type/save, refused
"No window" with 0 delivered; the corrected batch was then blocked as
"Replay blocked" although nothing had reached the desktop.
"""

import asyncio as a
import io
import time
import unittest

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_turns import Gate


class Desk(W.Session, Gate):
    def __init__(self, fail):
        super().__init__()
        self.fail = fail  # (action, reason, marks_input_first)
        self.done = []
        self.acted_at = 0.0

    def guard(self, epoch):
        if epoch != self.epoch:
            raise ValueError("Stopped")

    def validate(self, op):
        pass

    def screen_change(self, before, active=None):
        return "changed"

    def mark(self):
        self.acted_at = time.monotonic()

    def act(self, op, epoch):
        if self.fail and op["action"] == self.fail[0]:
            _, reason, marked = self.fail
            self.fail = None
            if marked:
                self.mark()  # input may have reached the desktop
            raise ValueError(reason)
        self.mark()
        self.done.append(op)


FOCUS = {"action": "focus", "text": "Nonexistent Notes"}
EDIT = [{"action": "key", "key": "ctrl+a"}, {"action": "type", "text": "hello"},
        {"action": "key", "key": "ctrl+s"}]
FIX = [{"action": "focus", "text": "Notes"}, *EDIT]


def call(cid, steps):
    return {"id": cid, "name": "desktop", "args": {"steps": steps}}


class Correction(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        W.logfile = io.StringIO()
        self._emit, W.emit = W.emit, lambda *_: None

    def tearDown(self):
        W.emit = self._emit

    def session(self, fail):
        s = Desk(fail)
        s.lock = a.Lock()
        s.recent = [object()]
        s.heard("open notes, select all, type hello and save")
        return s

    async def test_correction_allowed_after_proven_pre_dispatch_refusal(self):
        s = self.session(("focus", "No window", False))
        first = await s.execute(call("a", [FOCUS, *EDIT]))
        self.assertEqual(first["delivered"], 0)
        self.assertNotIn("Do not retry", first["error"])
        self.assertEqual(s.done, [])
        self.assertNotIn("Delivery uncertain · check desktop before repeating", s.checkpoint.done)
        # The identical batch is still a replay; a corrected one runs.
        self.assertEqual((await s.execute(call("b", [FOCUS, *EDIT])))["delivered"], 0)
        second = await s.execute(call("c", FIX))
        self.assertEqual(second["delivered"], 4, second)
        self.assertEqual([op["action"] for op in s.done], ["focus", "key", "type", "key"])

    async def test_no_correction_when_input_may_have_been_sent(self):
        for fail in (("focus", "No window", True),       # marked: input uncertain
                     ("focus", "Focus unavailable", False),  # not a lookup miss
                     ("type", "No window", False)):      # earlier steps delivered
            with self.subTest(fail=fail):
                s = self.session(fail)
                first = await s.execute(call("a", [FOCUS, *EDIT] if fail[0] == "focus" else FIX))
                self.assertIn("Do not retry", first["error"])
                done = list(s.done)
                again = await s.execute(call("b", [{"action": "focus", "text": "Other"}, *EDIT]))
                self.assertEqual(again["delivered"], 0)
                self.assertEqual(s.done, done)


if __name__ == "__main__":
    unittest.main()

"""Compact, text-free before/after evidence local to the batch's targets."""

import json
import os
import time
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from apps.desktop.scripts import windwalker_screen as WS
from tests.desktop.test_windwalker_turns import Base, call

FRAMES = Path(
    os.environ.get("WINDWALKER_QA_FRAMES")
    or os.path.expanduser(
        "~/.hermes/cache/scratch/hudlv/qa/e2e3/evidence-20261216-225202/"
        "trace/20261216-225038-3603509-74ac56/frames"
    )
)


def canvas():
    im = Image.new("RGB", (1600, 900), (30, 30, 30))
    d = ImageDraw.Draw(im)
    for x in range(0, 1600, 97):  # texture so nothing matches by accident
        d.line((x, 0, x + 300, 900), fill=(60, 60, 70))
    return im


def click(x, y):
    return {"action": "click", "x": x, "y": y}


class Evidence(unittest.TestCase):
    def test_click_local_change_is_reported_at_target(self):
        before = canvas()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((780, 430, 820, 470), fill=(240, 240, 240))
        ev = WS.action_evidence(before, after, [click(500, 500)])
        self.assertEqual(ev["targets"][0]["at"], [500, 500])
        self.assertEqual(ev["targets"][0]["near"], "changed")
        x0, y0, x1, y1 = ev["regions"][0]
        self.assertTrue(x0 <= 500 <= x1 and y0 <= 500 <= y1, ev)

    def test_change_elsewhere_leaves_target_unchanged(self):
        before = canvas()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((1300, 100, 1500, 300), fill=(240, 240, 240))
        ev = WS.action_evidence(before, after, [click(100, 800)])
        self.assertEqual(ev["targets"][0]["near"], "unchanged")
        self.assertGreater(ev["regions"][0][0], 700)

    def test_target_movement_is_measured(self):
        before = canvas()
        after = canvas()
        ImageDraw.Draw(before).rectangle((760, 420, 840, 480), fill=(200, 40, 40), outline=(255, 255, 0), width=6)
        ImageDraw.Draw(after).rectangle((808, 420, 888, 480), fill=(200, 40, 40), outline=(255, 255, 0), width=6)
        ev = WS.action_evidence(before, after, [click(500, 500)])
        dx, dy = ev["targets"][0]["moved"]
        self.assertTrue(20 <= dx <= 40 and abs(dy) <= 10, ev)

    def test_typing_away_from_click_target_is_flagged(self):
        before = canvas()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((1200, 50, 1400, 80), fill=(250, 250, 250))
        steps = [click(150, 200), {"action": "type", "text": "secret words"}]
        ev = WS.action_evidence(before, after, steps)
        self.assertEqual(ev["input_effect"], "elsewhere")
        self.assertNotIn("secret", json.dumps(ev))

    def test_no_change_is_explicit(self):
        before = canvas()
        ev = WS.action_evidence(before, before.copy(), [{"action": "key", "key": "ctrl+s"}])
        self.assertEqual((ev["changed_pct"], ev["regions"], ev["input_effect"]), (0, [], "none"))

    def test_evidence_is_fast_on_full_frames(self):
        before, after = canvas(), canvas()
        ImageDraw.Draw(after).rectangle((0, 0, 1600, 450), fill=(9, 9, 9))
        t = time.perf_counter()
        WS.action_evidence(before, after, [click(500, 500), click(10, 10), {"action": "type", "text": "x"}])
        self.assertLess(time.perf_counter() - t, 0.15)


@unittest.skipUnless(FRAMES.is_dir(), "QA evidence frames not present")
class RealFrames(unittest.TestCase):
    def frames(self, a, b):
        return [Image.open(FRAMES / f"{n:05d}.jpg").convert("RGB") for n in (a, b)]

    def test_typing_that_landed_in_another_app_is_elsewhere(self):
        # QA run: click on the editor at (150,200), then keys + typing that
        # actually landed in the file manager search (frames 34 -> 35).
        before, after = self.frames(34, 35)
        steps = [click(150, 200), {"action": "key", "key": "end"}, {"action": "key", "key": "return"},
                 {"action": "type", "text": "x"}, {"action": "key", "key": "ctrl+s"}]
        ev = WS.action_evidence(before, after, steps)
        self.assertEqual(ev["targets"][0]["near"], "unchanged", ev)
        self.assertEqual(ev["input_effect"], "elsewhere", ev)

    def test_typing_that_landed_in_the_editor_is_near_target(self):
        # Same batch shape at (200,200); the editor received the text (9 -> 10).
        before, after = self.frames(9, 10)
        steps = [click(200, 200), {"action": "key", "key": "end"}, {"action": "key", "key": "return"},
                 {"action": "type", "text": "x"}, {"action": "key", "key": "ctrl+s"}]
        ev = WS.action_evidence(before, after, steps)
        self.assertEqual(ev["input_effect"], "near_target", ev)


class BatchResult(Base):
    async def test_batch_result_carries_evidence_even_when_window_changed(self):
        self.s.show_label = lambda op: None
        self.speak("Click the button")
        before = canvas()
        self.s.recent = [before]
        self.s.active = "1"

        async def step(op, epoch):
            pass

        async def observe(epoch):
            after = before.copy()
            ImageDraw.Draw(after).rectangle((780, 430, 820, 470), fill=(240, 240, 240))
            self.s.recent = [after]
            self.s.active = "2"
            return True

        self.s.step = step
        self.s.refresh_target = lambda op, epoch: _noop()
        self.s.observe_after_action = observe
        res = await self.s.execute(call("a", [click(500, 500)]))
        self.assertEqual(res["screen"], "window_changed")
        self.assertEqual(res["evidence"]["targets"][0]["near"], "changed")


async def _noop():
    return None


if __name__ == "__main__":
    unittest.main()

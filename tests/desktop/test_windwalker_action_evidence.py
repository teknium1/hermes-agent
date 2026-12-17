"""Compact, text-free before/after evidence local to the batch's targets."""

import json
import unittest

from PIL import Image, ImageDraw

from apps.desktop.scripts import windwalker_screen as WS
from tests.desktop.test_windwalker_turns import Base, call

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

    def test_click_is_not_the_typing_target_after_keyboard_navigation(self):
        before = canvas()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((120, 50, 340, 80), fill="white")
        for shortcut in ("ctrl+a", "ctrl+end", "shift+home", "tab"):
            steps = [click(500, 500), {"action": "key", "key": shortcut},
                     {"action": "type", "text": "new"}, {"action": "key", "key": "ctrl+s"}]
            ev = WS.action_evidence(before, after, steps)
            self.assertEqual(ev["input_effect"], "visible")
            self.assertEqual(ev["targets"][0]["near"], "unchanged")

    def test_unused_focus_coordinates_are_not_caret_evidence(self):
        before = canvas()
        after = before.copy()
        ImageDraw.Draw(after).rectangle((136, 104, 328, 112), fill="white")
        steps = [{"action": "focus", "target": "Notes", "x": 250, "y": 250},
                 {"action": "key", "key": "ctrl+a"}, {"action": "type", "text": "new"}]
        ev = WS.action_evidence(before, after, steps)
        self.assertEqual(ev["input_effect"], "visible")
        self.assertNotIn("targets", ev)

    def test_no_change_is_explicit(self):
        before = canvas()
        ev = WS.action_evidence(before, before.copy(), [{"action": "key", "key": "ctrl+s"}])
        self.assertEqual((ev["changed_pct"], ev["regions"], ev["input_effect"]), (0, [], "none"))

    def test_evidence_bounds_target_work_and_output(self):
        from unittest.mock import patch

        with patch.object(WS, "_moved", return_value=None) as moved:
            ev = WS.action_evidence(canvas(), Image.new("RGB", (1600, 900), "white"),
                                    [click(x, 500) for x in range(400, 412)])
        self.assertEqual(moved.call_count, 4)
        self.assertEqual([p["at"][0] for p in ev["targets"]], [408, 409, 410, 411])


class BatchResult(Base):
    async def test_edit_detail_is_current_shared_pixels_only_and_not_in_receipt_json(self):
        import base64
        import io

        image = canvas()
        ImageDraw.Draw(image).rectangle((136, 104, 328, 112), fill="white")
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=90)
        self.s.live = True
        self.s.frame = 15
        self.s._shared_jpeg = (self.s.epoch, 15, base64.b64encode(buf.getvalue()).decode())
        result = {"frame": 15, "fresh_frame": True, "screen": "little_change", "steps": ["type"],
                  "evidence": {"regions": [[390, 766, 610, 850], [550, 766, 610, 783], [85, 116, 205, 125]]}}
        await self.s.respond(call("edit", []), result)
        receipt = self.responses()[0]
        detail = Image.open(io.BytesIO(base64.b64decode(receipt["parts"][0]["inlineData"]["data"])))
        self.assertEqual(detail.size, (960, 200))
        self.assertGreater(detail.getpixel((460, 100))[0], 200)
        self.assertNotIn("parts", result)
        for attr, value in [("held", True), ("paused", True), ("frame", 16), ("epoch", self.s.epoch + 1)]:
            old = getattr(self.s, attr, False)
            setattr(self.s, attr, value)
            await self.s.respond(call(attr, []), result)
            self.assertNotIn("parts", self.responses()[-1])
            setattr(self.s, attr, old)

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

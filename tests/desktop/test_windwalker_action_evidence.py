"""Compact, text-free before/after evidence local to the batch's targets."""

import json
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from apps.desktop.scripts import windwalker_live as WL, windwalker_screen as WS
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
        # The thin edited line is in a magnified tile (bright run wider than its 192 source px).
        tiles = self.parts(receipt)
        runs = [max(sum(1 for x in range(t.width) if t.getpixel((x, y))[0] > 200) for y in range(t.height))
                for t in tiles]
        self.assertGreater(max(runs), 192 * 1.4)
        self.assertNotIn("parts", result)
        for attr, value in [("held", True), ("paused", True), ("frame", 16), ("epoch", self.s.epoch + 1)]:
            old = getattr(self.s, attr, False)
            setattr(self.s, attr, value)
            await self.s.respond(call(attr, []), result)
            self.assertNotIn("parts", self.responses()[-1])
            setattr(self.s, attr, old)

    def share(self, image, frame=15, meta=None):
        import base64
        import io

        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=90)
        self.s.live = True
        self.s.frame = frame
        self.s._shared_jpeg = (self.s.epoch, frame, base64.b64encode(buf.getvalue()).decode(), meta)
        return image

    def parts(self, receipt):
        import base64
        import io

        return [Image.open(io.BytesIO(base64.b64decode(p["inlineData"]["data"]))).convert("RGB")
                for p in receipt.get("parts", ())]

    async def test_observe_attaches_magnified_tiles_of_focused_window(self):
        image = canvas()
        # A thin text-like strip inside the focused window, no change evidence at all.
        ImageDraw.Draw(image).rectangle((300, 200, 700, 400), fill=(250, 250, 250))
        ImageDraw.Draw(image).rectangle((320, 220, 420, 228), fill=(0, 0, 0))
        self.share(image, meta={"focus": [180, 200, 450, 450], "protected": False})
        result = {"delivered": 0, "steps": [], "frame": 15, "fresh_frame": True, "screen": "little_change"}
        await self.s.respond(call("look", [{"action": "observe"}]), result)
        receipt = self.responses()[0]
        tiles = self.parts(receipt)
        self.assertTrue(1 <= len(tiles) <= WS.DETAIL_PER_REPLY, receipt.get("detail"))
        for t in tiles:
            self.assertLessEqual(max(t.size), 768)
        # Magnified: the 400 px wide white panel spans more than 400 px in some tile.
        widest = max(sum(1 for x in range(t.width) if t.getpixel((x, t.height // 2))[0] > 230) for t in tiles)
        self.assertGreater(widest, 400)
        detail = receipt["response"]["detail"]
        self.assertEqual(detail["images"], len(tiles))
        self.assertNotIn("data", json.dumps(receipt["response"]))
        self.assertNotIn("detail", result)

    async def test_whole_window_change_after_typing_attaches_detail(self):
        image = canvas()
        ImageDraw.Draw(image).rectangle((100, 100, 1500, 800), fill=(245, 245, 245))
        self.share(image, meta={"focus": [62, 111, 937, 888], "protected": False})
        result = {"delivered": 2, "steps": ["click", "type"], "frame": 15, "fresh_frame": True,
                  "screen": "window_changed", "evidence": {"changed_pct": 70, "regions": [[62, 111, 937, 888]]}}
        await self.s.respond(call("edit", []), result)
        self.assertTrue(self.parts(self.responses()[0]))

    async def test_click_receipt_magnifies_only_the_click_target(self):
        """A click (a tab, a menu item) is verified where it landed: one tile
        centred on the target, not the window's reading-order tiles."""
        self.share(canvas(), meta={"focus": [0, 0, 1000, 1000], "protected": False})
        result = {"delivered": 1, "steps": ["click"], "frame": 15, "fresh_frame": True, "screen": "little_change",
                  "evidence": {"changed_pct": 1, "regions": [[600, 20, 700, 40]],
                               "targets": [{"at": [820, 30], "near": "changed"}]}}
        await self.s.respond(call("click", []), result)
        receipt = self.responses()[0]
        self.assertEqual(len(self.parts(receipt)), 1)
        (l, t, r, b), = receipt["response"]["detail"]["boxes"]
        self.assertTrue(l <= 820 <= r and t <= 30 <= b, receipt["response"]["detail"])

    async def test_actions_without_tiles_get_one_high_resolution_frame(self):
        self.enterContext(patch.object(WL, "_part_media_refused", False))
        self.share(canvas(), meta={"focus": [0, 0, 1000, 1000], "protected": False})
        result = {"delivered": 1, "steps": ["click"], "frame": 15, "fresh_frame": True, "screen": "little_change"}
        await self.s.respond(call("click", []), result)
        parts = self.responses()[0]["parts"]
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0]["mediaResolution"], {"level": "MEDIA_RESOLUTION_ULTRA_HIGH"})
        await self.s.respond(call("late", []), {**result, "fresh_frame": False})
        self.assertNotIn("parts", self.responses()[1])

    async def test_click_without_target_evidence_has_no_detail(self):
        self.enterContext(patch.object(WL, "part_media", lambda: None))  # tile rules only
        self.share(canvas(), meta={"focus": [0, 0, 1000, 1000], "protected": False})
        result = {"delivered": 1, "steps": ["click"], "frame": 15, "fresh_frame": True, "screen": "little_change"}
        await self.s.respond(call("click", []), result)
        self.assertNotIn("parts", self.responses()[0])
        await self.s.respond(call("scroll", []), {**result, "steps": ["scroll"],
                                                  "evidence": {"targets": [{"at": [5, 5], "near": "changed"}]}})
        self.assertNotIn("parts", self.responses()[1])

    async def test_detail_budget_per_turn(self):
        self.enterContext(patch.object(WL, "part_media", lambda: None))  # tile rules only
        image = self.share(canvas(), meta={"focus": [0, 0, 1000, 1000], "protected": False})
        result = {"delivered": 0, "steps": [], "frame": 15, "fresh_frame": True, "screen": "little_change"}
        for i in range(4):
            await self.s.respond(call(f"look{i}", [{"action": "observe"}]), result)
        total = sum(len(r.get("parts", ())) for r in self.responses())
        self.assertEqual(total, WS.DETAIL_PER_TURN)
        self.s.epoch += 1
        self.share(image, meta={"focus": [0, 0, 1000, 1000], "protected": False})
        await self.s.respond(call("next", [{"action": "observe"}]), result)
        self.assertTrue(self.responses()[-1].get("parts"))

    async def test_no_detail_when_held_paused_protected_or_stale(self):
        self.enterContext(patch.object(WL, "part_media", lambda: None))  # tile rules only
        result = {"delivered": 0, "steps": [], "frame": 15, "fresh_frame": True, "screen": "little_change"}
        ok = {"focus": [0, 0, 1000, 1000], "protected": False}
        cases = [("held", True, ok), ("paused", True, ok), ("frame", 16, ok), ("epoch", self.s.epoch + 1, ok),
                 ("live", True, {"focus": [0, 0, 1000, 1000], "protected": True})]
        for attr, value, meta in cases:
            self.share(canvas(), meta=meta)
            old = getattr(self.s, attr, False)
            setattr(self.s, attr, value)
            await self.s.respond(call(attr, [{"action": "observe"}]), result)
            self.assertNotIn("parts", self.responses()[-1], attr)
            setattr(self.s, attr, old)
        self.share(canvas(), meta=ok)
        await self.s.respond(call("fresh_false", []), {**result, "fresh_frame": False})
        self.assertNotIn("parts", self.responses()[-1])

    def test_focus_box_from_x11_rows(self):
        self.s.size = (2000, 1000)
        self.s._focus_rows = [["0x0a", "0", "77", "200", "100", "800", "500", "x", "Editor.Editor", "notes.txt"]]
        self.s.owner = lambda: "1"
        self.assertEqual(self.s.frame_focus("10"), {"focus": [100, 100, 500, 600], "protected": False})
        self.s.owner = lambda: "77"  # the HUD itself has focus
        self.assertFalse(self.s.frame_focus("10")["protected"])
        self.assertTrue(self.s.frame_focus(None)["protected"])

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
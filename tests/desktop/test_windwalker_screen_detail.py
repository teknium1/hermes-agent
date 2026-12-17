"""Screen feedback fidelity: native-resolution detail tiles and post-input frames."""

import asyncio
import base64
import io
import os
import time
import unittest
from unittest import mock

from PIL import Image, ImageDraw

from apps.desktop.scripts import windwalker_screen as WS
from tests.desktop.test_windwalker_screen import OWNER, Fake, row
from tests.waiting import async_wait_until


def big_fake(size, rows=None):
    w, h = size

    class Big(Fake):
        def xd(self, *args):
            if args[0] == "getdisplaygeometry":
                return f"{w} {h}"
            return super().xd(*args)

        def run_cmd(self, *argv):
            if argv[0] == "xrandr":
                return f"Screen 0: current {w} x {h}, maximum 32767 x 32767\nA connected primary {w}x{h}+0+0"
            return super().run_cmd(*argv)

    win = row(0x10, 100, 0, 0, w, h, "gedit.Gedit", "Notes.txt - gedit")
    rows = rows or [win]
    s = Big(rows, [int(r.split()[0], 16) for r in rows], screen=Image.new("RGB", size, "white"))
    s.listening = lambda: True
    return s


def stripes(im, box):
    """1 px black/white columns: legible only at native resolution."""
    d = ImageDraw.Draw(im)
    for x in range(box[0], box[2], 2):
        d.line((x, box[1], x, box[3]), fill="black")


def contrast(tile):
    lo, hi = tile.convert("L").getextrema()
    return hi - lo


async def one_frame(s):
    s.lock, s.frame, s.live = asyncio.Lock(), 0, True
    sent = asyncio.Event()

    async def send(**msg):
        sent.set()

    s.send = send
    video = asyncio.create_task(s.video())
    try:
        await asyncio.wait_for(sent.wait(), 3)
        await async_wait_until(lambda: getattr(s, "_shared_jpeg", None), timeout=3)
    finally:
        video.cancel()
        await asyncio.gather(video, return_exceptions=True)


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class NativeDetail(unittest.TestCase):
    def detail(self, s):
        result = {"delivered": 0, "steps": [], "frame": s.frame, "fresh_frame": True}
        out = s.read_detail(result)
        self.assertIsNotNone(out)
        parts, meta = out
        tiles = [Image.open(io.BytesIO(base64.b64decode(p["inlineData"]["data"]))) for p in parts]
        return tiles, meta

    def test_tab_receipt_drops_previous_image_during_next_send(self):
        async def run():
            s = big_fake((1600, 1000))
            s.lock, s.frame, s.live = asyncio.Lock(), 0, True
            sending = asyncio.Event()

            async def send(**msg):
                if s.frame == 1:
                    sending.set()
                    await asyncio.Event().wait()

            async def repaint(started):
                s.screen.paste("red", (0, 0, 1600, 1000))

            s.send, s.next_capture = send, repaint
            video = asyncio.create_task(s.video())
            try:
                await asyncio.wait_for(sending.wait(), 3)
                receipt = {"frame": 1, "fresh_frame": True, "outcome": "tab_selected",
                           "verified": True, "steps": ["click"], "delivered": 1}
                self.assertTrue(s.read_detail(receipt) is None, "previous JPEG attached during send")
            finally:
                video.cancel()
                await asyncio.gather(video, return_exceptions=True)

        asyncio.run(run())

    def test_native_capture_keeps_detail_only_for_shareable_frame(self):
        from apps.desktop.scripts.windwalker_native import NativeScreen

        image = Image.new("RGB", (3200, 1800), "white")
        stripes(image, (0, 0, 800, 100))
        buf = io.BytesIO()
        image.save(buf, "PNG")
        s = NativeScreen.__new__(NativeScreen)
        s.b = mock.Mock()
        s.b.capture.return_value.png_b64 = base64.b64encode(buf.getvalue()).decode()
        s.native_size = None
        s.screen_size = lambda: image.size
        s.current = lambda: (42, 1)
        s.sensitive_visible = mock.Mock(side_effect=[False, False, False, True])
        self.assertIsNotNone(s.private_frame())
        self.assertEqual(s.last.size, (1600, 900))
        self.assertEqual(contrast(s._frame_native.crop((20, 0, 500, 60))), 255)
        self.assertIsNone(s.private_frame())
        self.assertIsNone(s._frame_native)

    def test_tab_readback_uses_destination_not_tab_strip_or_previous_page(self):
        s = big_fake((3200, 2000))
        asyncio.run(one_frame(s))
        result = {"frame": s.frame, "fresh_frame": True, "outcome": "tab_selected",
                  "verified": True, "steps": ["click"], "delivered": 1}
        parts, meta = s.read_detail(result)
        self.assertEqual(parts[0]["inlineData"]["data"], s._shared_jpeg[2])
        self.assertEqual(meta["boxes"], [[0, 0, 1000, 1000]])
        s.epoch += 1
        self.assertIsNone(s.read_detail(result))

    def test_requested_form_observation_skips_one_unchanged_pending_frame(self):
        async def run(changed):
            s = big_fake((800, 500))
            await one_frame(s)
            s.sent = [{"action": "type"}, {"action": "click"}]
            s.read_detail({"frame": s.frame, "fresh_frame": True, "outcome": "unverified",
                           "steps": ["type", "click"], "delivered": 2})
            s.acted_at = s._sent_capture_at
            s._sent_capture_at += 1
            s.frame += 1
            s.recent.append(s.recent[-1].copy())
            if changed:
                ImageDraw.Draw(s.recent[-1]).rectangle((320, 310, 450, 330), fill="black")
            task = asyncio.create_task(s.observe_after_action(s.epoch))
            await asyncio.sleep(0)
            self.assertEqual(task.done(), changed)
            s.frame += 1
            s._sent_capture_at += 1
            s._frame_sent.set()
            self.assertTrue(await asyncio.wait_for(task, 0.5))
        for changed in (True, False):
            asyncio.run(run(changed))

    def test_delayed_form_observations_keep_the_status_in_view(self):
        s = big_fake((1600, 1000))
        asyncio.run(one_frame(s))
        s._detail_spent = (s.epoch, 2)  # tab and initial submission
        s.sent = [{"action": "type"}, {"action": "click"}]
        for left in (1, 0):
            receipt = {"frame": s.frame, "fresh_frame": True, "steps": [], "delivered": 0,
                       "observations_left": left, "outcome": "unverified"}
            parts, meta = s.read_detail(receipt)
            self.assertEqual(meta["boxes"], [[0, 0, 1000, 1000]])
            self.assertEqual(parts[0]["inlineData"]["data"], s._shared_jpeg[2])
        self.assertIsNone(s.read_detail(receipt))

    def test_extra_navigation_does_not_spend_last_form_image_while_pending(self):
        s = big_fake((1600, 1000))
        asyncio.run(one_frame(s))
        s._detail_spent = (s.epoch, 3)  # two tab receipts and a submission
        s.sent = [{"action": "type"}, {"action": "click"}]
        receipt = {"frame": s.frame, "fresh_frame": True, "steps": [], "delivered": 0,
                   "observations_left": 1, "outcome": "unverified"}
        self.assertIsNone(s.read_detail(receipt))
        receipt["observations_left"] = 0
        parts, _ = s.read_detail(receipt)
        self.assertEqual(parts[0]["inlineData"]["data"], s._shared_jpeg[2])
        self.assertIsNone(s.read_detail(receipt))

    def test_form_result_includes_status_outside_the_edited_fields(self):
        s = big_fake((3200, 2000))
        asyncio.run(one_frame(s))
        result = {"frame": s.frame, "fresh_frame": True, "outcome": "unverified",
                  "steps": ["click", "type", "click"], "delivered": 3}
        parts, meta = s.read_detail(result)
        self.assertEqual(meta["boxes"], [[0, 0, 1000, 1000]])
        self.assertEqual(parts[0]["inlineData"]["data"], s._shared_jpeg[2])
        self.assertNotIn("new tab", meta["note"])
        self.assertIn("without recapping", meta["note"])
        self.assertFalse(result.get("verified"))

    def test_hidpi_detail_tiles_keep_text_the_thumbnail_lost(self):
        s = big_fake((3200, 2000))
        stripes(s.screen, (0, 0, 3200, 2000))
        asyncio.run(one_frame(s))
        self.assertEqual(s.last.size, (1600, 1000))  # the live frame is downscaled
        self.assertLess(contrast(s.last.crop((100, 100, 400, 300))), 80)
        tiles, _meta = self.detail(s)
        for t in tiles:
            self.assertLessEqual(t.size, (768, 480))  # same per-image cost as before
            self.assertGreater(contrast(t.crop((100, 100, 300, 300))), 150)

    def test_native_detail_is_privacy_masked_like_the_frame(self):
        term = row(0x20, 200, 0, 0, 1600, 1000, "xterm.XTerm", "bash")
        win = row(0x10, 100, 1600, 0, 1600, 2000, "gedit.Gedit", "Notes.txt - gedit")
        s = big_fake((3200, 2000), rows=[term, win])
        stripes(s.screen, (0, 0, 3200, 2000))
        asyncio.run(one_frame(s))
        native = s._shared_jpeg[4]
        self.assertEqual(native.size, (3200, 2000))
        # Terminal area is blacked out in native pixels too.
        self.assertLess(contrast(native.crop((100, 100, 1500, 900))), 10)
        self.assertGreater(contrast(native.crop((2000, 1200, 3000, 1900))), 150)

    def test_small_display_keeps_magnified_frame_crops(self):
        s = big_fake((1000, 500))
        stripes(s.screen, (0, 0, 1000, 500))
        asyncio.run(one_frame(s))
        self.assertIsNone(s._shared_jpeg[4])  # nothing extra retained
        tiles, _ = self.detail(s)
        self.assertEqual(tiles[0].size, (768, 480))


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class PostInputFrame(unittest.TestCase):
    def test_post_input_frame_waits_for_repaint(self):
        """An app repaints shortly after input; a frame grabbed the same
        instant still shows the old screen and must not count as fresh."""

        async def go():
            s = big_fake((1000, 500))
            s.lock, s.frame, s.live = asyncio.Lock(), 0, True

            async def send(**msg):
                pass

            s.send = send
            s.mark(s.epoch)  # capture is due right now: the worst case

            async def repaint():
                await asyncio.sleep(0.06)  # health: allow HX013 -- the app's repaint latency is the behaviour under test
                s.screen = Image.new("RGB", (1000, 500), "black")

            paint = asyncio.create_task(repaint())
            video = asyncio.create_task(s.video())
            await asyncio.sleep(0)  # the pump installs its frame signal
            try:
                self.assertTrue(await asyncio.wait_for(s.observe_after_action(s.epoch), 3))
                await paint
                self.assertEqual(s.recent[-1].getpixel((10, 10)), (0, 0, 0), "stale post-input frame")
            finally:
                video.cancel()
                await asyncio.gather(video, return_exceptions=True)

        asyncio.run(go())

    def test_post_input_frame_is_not_held_to_idle_cadence(self):
        async def go():
            s = big_fake((1000, 500))
            s.lock, s.frame, s.live = asyncio.Lock(), 0, True

            async def send(**msg):
                pass

            s.send = send
            video = asyncio.create_task(s.video())
            waits = []
            try:
                for _ in range(3):
                    await asyncio.sleep(0.3)  # health: allow HX013 -- input landing mid-cadence is the behaviour under test
                    s.mark(s.epoch)
                    marked = time.monotonic()
                    self.assertTrue(await asyncio.wait_for(s.observe_after_action(s.epoch), 3))
                    waits.append(time.monotonic() - marked)
            finally:
                video.cancel()
                await asyncio.gather(video, return_exceptions=True)
            self.assertLess(max(waits), 0.5, waits)

        asyncio.run(go())

    def test_idle_cadence_is_unchanged(self):
        async def go():
            s = big_fake((1000, 500))
            s.lock, s.frame, s.live = asyncio.Lock(), 0, True

            async def send(**msg):
                pass

            s.send = send
            video = asyncio.create_task(s.video())
            await asyncio.sleep(2.3)  # health: allow HX013 -- the idle frame rate over time is the behaviour under test
            video.cancel()
            await asyncio.gather(video, return_exceptions=True)
            self.assertLessEqual(s.frame, 3)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()

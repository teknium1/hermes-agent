"""Microphone audio spoken while Windwalker reconnects reaches the new stream once."""

import asyncio as a
import base64
import io
import struct
import time
import unittest

from apps.desktop.scripts import windwalker as W
from apps.desktop.scripts import windwalker_audio as audio
from tests.desktop.test_windwalker_turns import FakeWS, S
from tests.waiting import async_wait_until


def pcm(tag, loud=True):
    """One real 32 ms frame: 512 int16 samples, tagged in the first sample."""
    level = 4000 if loud else 3
    samples = [tag] + [level if i % 2 else -level for i in range(511)]
    return base64.b64encode(struct.pack("<512h", *samples)).decode()


def sent_tags(ws):
    out = []
    for m in ws.out:
        data = m.get("realtimeInput", {}).get("audio", {}).get("data")
        if data:
            out.append(struct.unpack_from("<h", base64.b64decode(data))[0])
    return out


class Gap(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(setattr, W, "logfile", W.logfile)
        self.addCleanup(setattr, W, "emit", W.emit)
        W.logfile = io.StringIO()
        self.reset_session()

    def reset_session(self):
        W.emit = lambda kind, text: None
        self.s = S()
        self.s.duplex.emit = lambda kind, text: None
        self.s.ws = FakeWS()
        self.s.live = True

    def mic(self, *tags, loud=True):
        for t in tags:
            self.s.line("mic " + pcm(t, loud))

    async def pump_audio(self, count):
        """Run the real audio task on the stream until `count` frames are sent."""
        task = a.create_task(self.s.audio())
        try:
            await self.sent(count)
        finally:
            task.cancel()
            await a.gather(task, return_exceptions=True)
        return sent_tags(self.s.ws)

    async def sent(self, count):
        await async_wait_until(lambda: len(sent_tags(self.s.ws)) >= count, timeout=3)
        for _ in range(20):
            await a.sleep(0)  # room for a duplicate to surface
        return sent_tags(self.s.ws)

    def reconnect_gap(self):
        # What the stream loop does when a pump ends: socket gone, reset.
        self.s.live = False
        W.live_transport.retire(self.s)

    async def test_resumed_gap_replays_once_in_order_before_live_audio(self):
        self.mic(1, 2)
        self.assertEqual(await self.pump_audio(2), [1, 2])
        self.mic(3)
        self.reconnect_gap()
        self.mic(4, 5)
        self.s.ws = FakeWS()  # the replacement socket
        # Not listening until the new pump shares its first frame: hold, keep order.
        self.mic(6)
        task = a.create_task(self.s.audio())
        for _ in range(20):
            await a.sleep(0)
        self.assertEqual(sent_tags(self.s.ws), [])
        self.s.live = True
        self.s.end_gap(True)
        self.mic(7)
        await self.sent(5)
        self.mic(8)
        await self.sent(6)
        task.cancel()
        await a.gather(task, return_exceptions=True)
        self.assertEqual(sent_tags(self.s.ws), [3, 4, 5, 6, 7, 8])
        self.assertFalse(self.s.await_speech)  # buffered speech is fresh input
        self.assertFalse(self.s.duplex.gap_active())

    async def test_back_to_back_handoffs_preserve_only_native_audio(self):
        self.reconnect_gap()
        self.mic(1, 2)
        self.s.ws = FakeWS([{"serverContent": {"interrupted": True}}])
        await self.s.receive()
        self.reconnect_gap()
        self.mic(3, 4)
        self.s.live = True
        self.s.end_gap(True)
        self.assertEqual(await self.pump_audio(4), [1, 2, 3, 4])

    async def test_overflow_after_first_frame_notifies_once_and_resume_waits(self):
        events = []
        W.emit = self.s.duplex.emit = lambda k,t: events.append((k,t))
        self.reconnect_gap()
        self.s.pause(True)
        self.s.pause(False)
        self.assertNotIn(("status", "Listening"), events)
        self.mic(*range(audio.GAP_FRAMES))
        self.s.live = True
        self.s.end_gap(True)
        self.mic(333, 334)
        self.assertEqual(sum("repeat" in msg for _,msg in events), 1)
        self.assertEqual(await self.pump_audio(1), [334])

    async def test_context_loss_discards_buffered_audio(self):
        self.reconnect_gap()
        self.mic(3, 4)
        self.s.ws = FakeWS()
        self.s.end_gap(False)
        self.s.live = True
        self.mic(9)
        self.assertEqual(await self.pump_audio(1), [9])
        self.assertTrue(self.s.await_speech is False)

    async def test_pause_stop_and_hold_flush_the_gap(self):
        for change in (
            lambda: self.s.line("pause"),
            lambda: setattr(self.s, "held", True),
            lambda: setattr(self.s, "approval_pending", True),
            lambda: self.s.line("stop"),
        ):
            with self.subTest(change=change):
                self.reset_session()
                self.reconnect_gap()
                self.mic(3, 4)
                change()
                self.mic(5)
                # Reverting the state must not revive anything captured before it.
                self.s.paused = False
                self.s.held = False
                self.s.approval_pending = False
                self.s.stop.clear()
                self.s.ws = FakeWS()
                self.s.end_gap(True)
                self.s.live = True
                self.mic(9)
                self.assertEqual(await self.pump_audio(1), [9])

    async def test_stale_or_overflowing_gap_is_dropped_whole(self):
        self.reconnect_gap()
        self.mic(3)
        self.s.duplex.gap[0] = (time.monotonic() - audio.GAP_SECONDS - 1, pcm(3))
        self.mic(4)
        self.s.ws = FakeWS()
        self.s.end_gap(True)
        self.s.live = True
        self.mic(9)
        self.assertEqual(await self.pump_audio(1), [9])

        self.s.ws = FakeWS()
        self.reconnect_gap()
        self.mic(*range(10, 11 + audio.GAP_FRAMES))  # one frame past the bound
        self.assertEqual(len(self.s.duplex.gap), 0)
        self.s.end_gap(True)
        self.s.live = True
        self.mic(99)
        self.assertEqual(await self.pump_audio(1), [99])

    async def test_last_speech_tracks_loud_accepted_frames_only(self):
        self.assertEqual(self.s.last_speech, 0.0)
        self.mic(1, loud=False)
        self.assertEqual(self.s.last_speech, 0.0)
        self.mic(1)
        live_at = self.s.last_speech
        self.assertGreater(live_at, 0)
        self.reconnect_gap()
        self.mic(2)
        self.assertGreater(self.s.last_speech, live_at)
        gap_at = self.s.last_speech
        self.s.pause(True)
        self.mic(3)
        self.assertEqual(self.s.last_speech, gap_at)

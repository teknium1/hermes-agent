"""Live microphone frames survive a busy worker loop in order (no mid-word loss)."""

import asyncio as a
import base64
import struct
import time
import unittest
from unittest import mock

from apps.desktop.scripts import windwalker_audio as audio


def pcm(tag):
    samples = [tag] + [4000 if i % 2 else -4000 for i in range(511)]
    return base64.b64encode(struct.pack("<512h", *samples)).decode()


def tag(data):
    return struct.unpack_from("<h", base64.b64decode(data))[0]


class MicBurst(unittest.TestCase):
    def test_stalled_loop_burst_reaches_stream_whole_and_ordered(self):
        async def run():
            duplex = audio.DuplexAudio(lambda *_: None)
            # One stdin burst after a ~600 ms stall: 20 frames of one utterance.
            for i in range(20):
                duplex.feed(pcm(i), listening=True, holdable=True)
            with mock.patch.object(audio, "time") as clock:
                clock.monotonic.return_value = time.monotonic() + 0.4
                got = [tag(await duplex.next_frame()) for _ in range(20)]
            self.assertGreaterEqual(duplex.queue_ms, 399)
            return got, duplex.dropped

        got, dropped = a.run(run())
        self.assertEqual(got, list(range(20)))
        self.assertEqual(dropped, 0)

    def test_overflow_and_stale_frames_are_counted(self):
        async def run():
            duplex = audio.DuplexAudio(lambda *_: None)
            for i in range(audio.LIVE_FRAMES + 3):
                duplex.feed(pcm(i), listening=True, holdable=True)
            self.assertEqual(duplex.dropped, 3)
            first = tag(await duplex.next_frame())
            self.assertEqual(first, 3)
            # Age out everything still queued, then deliver a fresh frame.
            later = time.monotonic() + audio.LIVE_MAX_AGE + 1
            with mock.patch.object(audio.time, "monotonic", return_value=later):
                duplex.feed(pcm(999), listening=True, holdable=True)
                out = tag(await duplex.next_frame())
            return out, duplex.dropped

        out, dropped = a.run(run())
        self.assertEqual(out, 999)
        self.assertEqual(dropped, 3 + audio.LIVE_FRAMES - 1)


if __name__ == "__main__":
    unittest.main()

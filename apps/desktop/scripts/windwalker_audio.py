"""Bounded PCM transport. Chromium owns both devices for acoustic echo cancellation."""

import asyncio
import base64
import time


class DuplexAudio:
    def __init__(self, emit):
        self.emit = emit
        self.frames = asyncio.Queue(maxsize=6)
        self.last = 0.0

    def feed(self, data, listening):
        if len(data) != 1368 or len(base64.b64decode(data, validate=True)) != 1024:
            raise ValueError("Malformed microphone frame")
        self.last = time.monotonic()
        if listening:
            if self.frames.full():
                self.frames.get_nowait()
            self.frames.put_nowait((self.last, data))

    async def ready(self, stop):
        # Do not open a billable session until Chromium delivers real PCM.
        deadline = time.monotonic() + 25
        while not self.last and not stop.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return bool(self.last) and not stop.is_set()

    def flowing(self):
        # Checked once more just before the session is bought.
        return time.monotonic() - self.last < 3

    async def next_frame(self):
        while True:
            try:
                at, data = await asyncio.wait_for(self.frames.get(), 2)
                if time.monotonic() - at < 0.25:
                    return data
            except TimeoutError:
                if time.monotonic() - self.last > 3:
                    raise RuntimeError("Microphone stopped") from None

    def flush(self, *, discard_input=True):
        if discard_input:
            while not self.frames.empty():
                self.frames.get_nowait()
        try:
            self.emit("audio-flush", "")
        except OSError:
            # No player remains (EPIPE; EINVAL on Windows). Never skip the
            # gateway close in Session.run.
            pass

    def play(self, data):
        self.emit("audio-play", base64.b64encode(data).decode())

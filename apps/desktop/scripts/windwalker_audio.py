"""Bounded PCM transport. Chromium owns both devices for acoustic echo cancellation."""

import asyncio
import base64
import time
from collections import deque

# Speech spoken while a Live socket is replaced is held, not lost. Bounded in
# both size and age: a gap that outgrows either is dropped whole, because the
# tail of an instruction without its head can ask for something else.
GAP_SECONDS = 8.0
GAP_FRAMES = 250  # 8 s of 32 ms frames, ~340 KB of base64
# Live frames wait here while the event loop is busy (model turn, screenshot,
# tool dispatch). Stdin is read in 4 KB bursts, so a short stall arrives as a
# burst of frames; a few-frame queue evicted the middle of the user's words.
# Hold ~2 s and send it in order: late audio is still the user's instruction.
LIVE_FRAMES = 64
LIVE_MAX_AGE = 2.0


def loud(data):
    """Whether a validated frame carries speech rather than room noise."""
    samples = memoryview(base64.b64decode(data)).cast("h")
    return max(map(abs, samples)) > 500


class DuplexAudio:
    def __init__(self, emit):
        self.emit = emit
        self.frames = asyncio.Queue(maxsize=LIVE_FRAMES)
        # Live frames lost to overflow or age; traced by the worker.
        self.dropped = 0
        self.queue_ms = 0
        self.last = 0.0
        self.last_speech = 0.0
        # Loud frames kept for a stream; the speech gate compares counts.
        self.voiced = 0
        # Open from begin_gap until the replacement stream drains it.
        self.gap = None
        self.overflowed = False
        self.replaying = False

    def feed(self, data, listening, holdable=False):
        if len(data) != 1368 or len(base64.b64decode(data, validate=True)) != 1024:
            raise ValueError("Malformed microphone frame")
        self.last = time.monotonic()
        if self.gap is not None:
            if not holdable:
                # Paused, held, awaiting approval or stopping: nothing captured
                # before it may reach the next stream.
                self.gap.clear()
                return
            if self.overflowed or len(self.gap) >= GAP_FRAMES:
                if self.replaying:
                    self.lost_audio()
                    return
                self.overflowed = True
                self.gap.clear()
                return
            self.gap.append((self.last, data))
        elif listening:
            if self.frames.full():
                self.frames.get_nowait()
                self.dropped += 1
            self.frames.put_nowait((self.last, data))
        else:
            return
        if loud(data):
            self.last_speech = self.last
            self.voiced += 1

    def begin_gap(self, holdable):
        # Frames still queued were never sent: they lead the gap, once.
        if self.gap is None or not holdable:
            self.gap = deque()
            self.overflowed = False
        self.replaying = False
        while not self.frames.empty():
            frame = self.frames.get_nowait()
            if holdable:
                self.gap.append(frame)

    def end_gap(self, keep):
        if self.gap is None:
            return False
        stale = self.gap and time.monotonic() - self.gap[0][0] > GAP_SECONDS
        if not keep or stale or self.overflowed:
            self.close_gap()
            return False
        # Replay waits until the new stream listens; later frames join the
        # same buffer so the stream hears one ordered utterance.
        self.replaying = True
        return True

    def lost_audio(self):
        self.close_gap()
        self.emit("action", "Audio interrupted · repeat your instruction")

    def close_gap(self):
        self.gap = None
        self.overflowed = False
        self.replaying = False

    def gap_active(self):
        return self.gap is not None

    def replay_pending(self):
        return self.replaying and self.gap is not None

    def replayed(self):
        while self.replay_pending() and self.gap:
            at, data = self.gap.popleft()
            if time.monotonic() - at <= GAP_SECONDS:
                return data
            self.lost_audio()
        if self.replay_pending():
            self.close_gap()  # drained: live frames use the queue again
        return None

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
        self.queue_ms = 0
        data = self.replayed()
        if data is not None:
            return data
        while True:
            try:
                at, data = await asyncio.wait_for(self.frames.get(), 2)
                age = time.monotonic() - at
                if age < LIVE_MAX_AGE:
                    self.queue_ms = round(age * 1000, 2)
                    return data
                self.dropped += 1
            except TimeoutError:
                if time.monotonic() - self.last > 3:
                    raise RuntimeError("Microphone stopped") from None

    def flush(self, *, discard_input=True):
        if discard_input:
            while not self.frames.empty():
                self.frames.get_nowait()
            if self.gap:
                self.gap.clear()
        try:
            self.emit("audio-flush", "")
        except OSError:
            # No player remains (EPIPE; EINVAL on Windows). Never skip the
            # gateway close in Session.run.
            pass

    def play(self, data):
        self.emit("audio-play", base64.b64encode(data).decode())

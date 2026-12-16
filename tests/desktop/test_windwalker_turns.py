"""Turn/session reliability regression tests."""

import asyncio as a
import io, json, os, sys, time, unittest, types
from apps.desktop.scripts import windwalker as W
from datetime import UTC


class Gate:
    """Minimal stand-in for windwalker_intent.IntentGate."""

    def __init__(self):
        super().__init__()
        self.resets = 0
        self.heard_texts = []
        self.replies = []
        self.authorized = []
        self.deny = False

    def intent_reset(self):
        self.resets += 1

    def intent_heard(self, text):
        self.heard_texts.append(text)

    def intent_reply(self, line):
        if line.startswith("approve") or line == "cleared":
            self.replies.append(line)
            return True
        return False

    async def authorize(self, steps, epoch):
        self.authorized.append((list(steps), epoch))
        if self.deny:
            raise ValueError("Denied")


class S(W.Session, Gate):
    pass


class FakeWS:
    def __init__(self, frames=(), delay=0):
        self.out = []
        self.frames = list(frames)
        self.delay = delay

    async def send(self, raw):
        self.out.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        await a.sleep(0)
        f = self.frames.pop(0)
        return f if isinstance(f, (str, bytes)) else json.dumps(f)


def call(cid, steps, name="desktop"):
    return {"id": cid, "name": name, "args": {"steps": steps}}


LABEL = {"action": "label", "x": 10, "y": 10, "text": "here"}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        W.logfile = io.StringIO()
        W.SPEAK = False
        self._emit = W.emit
        W.emit = lambda kind, text: self.events.append((kind, text))
        self.s = S()
        self.s.lock = a.Lock()
        self.s.ws = FakeWS()
        self.s.recent = [object()]

    def tearDown(self):
        W.emit = self._emit

    def responses(self):
        return [
            r
            for m in self.s.ws.out
            for r in m.get("toolResponse", {}).get("functionResponses", [])
        ]

    def speak(self, text="put a label here"):
        self.s.heard(text)


class History(unittest.TestCase):
    def test_focus_is_not_a_second_edit(self):
        focus = {"action": "focus", "text": "Notes"}
        for key in ("ctrl+z", "ctrl+shift+z", "ctrl+y"):
            op = {"action": "key", "key": key}
            self.assertFalse(W.conflicting_history([focus, op]))
            self.assertTrue(W.conflicting_history([op, op]))
            self.assertTrue(
                W.conflicting_history([{"action": "type", "text": "oops"}, op])
            )


class Stdin(Base):
    def test_commands(self):
        r, w = os.pipe()
        old = sys.stdin
        sys.stdin = os.fdopen(r)
        try:
            self.s.beat = 0
            os.write(w, b"heartbeat\npau")
            self.s.command()
            self.assertFalse(self.s.paused)
            self.assertGreater(self.s.beat, 0)
            os.write(w, b"se\napprove 1\ncleared\ngarbage\n")
            self.s.command()
            self.assertTrue(self.s.paused)
            self.assertEqual(self.s.replies, ["approve 1", "cleared"])
            os.write(w, b"resume\nstop\n")
            self.s.command()
            self.assertFalse(self.s.paused)
            self.assertTrue(self.s.stop.is_set())
            os.close(w)
            self.s.stop.clear()
            self.s.command()
            self.assertTrue(self.s.stop.is_set())
        finally:
            sys.stdin.close()
            sys.stdin = old

    async def test_deadman(self):
        self.s.beat = time.monotonic() - 9
        await a.wait_for(self.s.deadman(), 2)
        self.assertTrue(self.s.stop.is_set())
        self.assertIn("error", [k for k, _ in self.events])


class Turns(Base):
    def test_stop_sharing_not_dictated_text(self):
        self.speak("Type the words stop sharing.")
        self.assertFalse(self.s.stop.is_set())
        self.s.new_turn()
        self.speak("Stop sharing my screen.")
        self.assertTrue(self.s.stop.is_set())

    async def test_requires_server_transcription(self):
        self.s.voice = time.monotonic()  # loud noise alone
        r = await self.s.execute(call("a", [LABEL]))
        self.assertIn("error", r)
        self.assertEqual(self.s.authorized, [])

    async def test_label_authorized_and_transcript_accumulates(self):
        self.speak("put a ")
        self.speak("label here")
        self.assertEqual(self.s.heard_texts[-1], "put a label here")
        self.assertEqual(self.events[-1], ("partial", "put a label here"))
        r = await self.s.execute(call("a", [LABEL]))
        self.assertEqual(r["delivered"], 1)
        self.assertEqual(len(self.s.authorized), 1)
        self.assertNotIn(("clear", ""), self.events)

    async def test_stale_speech_refused(self):
        self.speak()
        self.s.heard_at -= 9
        self.assertIn("error", await self.s.execute(call("a", [LABEL])))

    async def test_denied(self):
        self.speak()
        self.s.deny = True
        self.assertIn("error", await self.s.execute(call("a", [LABEL])))

    async def test_new_turn_resets(self):
        self.speak()
        e = self.s.epoch
        self.s.turn_open = False
        self.s.last_chunk -= 2
        self.speak("next")
        self.assertEqual(self.s.epoch, e + 1)
        self.assertEqual(self.s.turn_text, "next")
        self.assertGreaterEqual(self.s.resets, 2)

    async def test_pause_requires_fresh_speech(self):
        self.speak()
        self.s.pause(True)
        self.s.pause(False)
        self.assertIn("error", await self.s.execute(call("a", [LABEL])))

    async def test_malformed_calls(self):
        self.speak()
        for c in [
            {"id": "x", "name": "desktop", "args": "nope"},
            {"id": "y", "name": "desktop", "args": {"steps": [1]}},
            {"id": "z", "name": "other", "args": {"steps": [LABEL]}},
            call("w", [{"action": "type"}]),
        ]:
            self.assertIn("error", await self.s.execute(c))


class Receive(Base):
    async def test_talk_over_keeps_microphone_prefix_but_pause_discards_it(self):
        import base64

        self.s.live = True
        packet = "mic " + base64.b64encode(bytes(1024)).decode()
        self.s.line(packet)
        self.s.line("barge")
        self.assertEqual(self.s.duplex.frames.qsize(), 1)
        self.s.pause(True)
        self.s.line(packet)
        self.assertTrue(self.s.duplex.frames.empty())

    async def test_interruption_discards_old_instruction_and_audio(self):
        self.speak("Click the green button")
        self.s.ws = FakeWS(
            [
                {
                    "serverContent": {
                        "interrupted": True,
                        "inputTranscription": {"text": "Click Next"},
                    }
                }
            ]
        )
        await self.s.receive()
        self.assertEqual(self.s.turn_text, "Click Next")
        self.assertIn(("audio-flush", ""), self.events)

    async def run_receive(self, frames, delay=0):
        self.s.ws = FakeWS(frames, delay)
        worker = a.create_task(self.s.actions())
        await self.s.receive()
        await a.wait_for(self.s.queue.join(), 2)
        worker.cancel()

    async def test_every_id_answered_except_cancelled(self):
        await self.run_receive(
            [
                "not json",
                b"[1]",
                {"serverContent": "x"},
                {"toolCall": {"functionCalls": [call("n1", [LABEL]), {"bad": 1}]}},
                {"serverContent": {"inputTranscription": {"text": "label it"}}},
                {
                    "toolCall": {
                        "functionCalls": [call("n2", [LABEL]), call("c1", [LABEL])]
                    }
                },
                {"toolCallCancellation": {"ids": ["c1"]}},
                {"toolCall": {"functionCalls": [call("n2", [LABEL])]}},
            ]
        )
        ids = [r["id"] for r in self.responses()]
        self.assertEqual(sorted(ids), ["n1", "n2"])

    async def test_paused_call_answered(self):
        self.s.paused = True
        await self.run_receive([{"toolCall": {"functionCalls": [call("p", [LABEL])]}}])
        self.assertEqual([r["id"] for r in self.responses()], ["p"])

    async def test_cancel_during_batch(self):
        self.speak()
        gate = a.Event()

        async def slow(steps, epoch):
            await gate.wait()

        self.s.authorize = slow
        self.s.ws = FakeWS(
            [
                {"toolCall": {"functionCalls": [call("b", [LABEL])]}},
                {"toolCallCancellation": {"ids": ["b"]}},
            ],
            0.01,
        )
        worker = a.create_task(self.s.actions())
        await self.s.receive()  # completes while batch is blocked
        self.assertIn("b", self.s.cancelled)
        gate.set()
        await a.wait_for(self.s.queue.join(), 2)
        worker.cancel()
        self.assertEqual(self.responses(), [])
        self.assertNotIn(("action", "here"), self.events)


class Close(Base):
    async def test_parent_lost_during_playback_cannot_preempt_close(self):
        def broken(kind, text):
            raise BrokenPipeError()

        self.s.duplex.emit = broken
        self.s.halt("stdin_eof")
        self.assertTrue(self.s.stop.is_set())

    async def test_retry_and_confirm(self):
        n = {"post": 0}

        def api(method, path="", **kw):
            if method == "POST":
                n["post"] += 1
                if n["post"] < 3:
                    raise OSError("net")
                return {}
            return {"session": {"status": "closed"}}

        W.api, old = api, W.api
        try:
            self.assertTrue(await self.s.close("/gls_x"))
        finally:
            W.api = old
        self.assertEqual(n["post"], 3)
        self.assertEqual(self.events[-1][0], "closed")

    async def test_closed_receipt_survives_parent_exit(self):
        from unittest.mock import patch

        with (
            patch.object(W, "api", return_value={"session": {"status": "closed"}}),
            patch.object(W, "emit", side_effect=BrokenPipeError),
        ):
            self.assertTrue(await self.s.close("/gls_x"))

    async def test_unconfirmed(self):
        def api(method, path="", **kw):
            raise OSError("down")

        W.api, old = api, W.api
        try:
            self.assertFalse(await self.s.close("/gls_x"))
        finally:
            W.api = old
        self.assertEqual(self.events[-1][0], "error")

    def test_budget(self):
        from datetime import datetime, timezone, timedelta

        exp = (datetime.now(UTC) + timedelta(seconds=300)).isoformat()
        self.assertAlmostEqual(
            self.s.budget({"session": {"expires_at": exp}}), 135, delta=2
        )
        self.assertEqual(self.s.budget({"session": {}}), 135)
        past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        with self.assertRaises(ValueError):
            self.s.budget({"session": {"expires_at": past}})


if __name__ == "__main__":
    unittest.main()

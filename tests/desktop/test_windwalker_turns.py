"""Turn/session reliability regression tests."""

import asyncio as a
import base64
import io, json, os, sys, threading, time, unittest, types
from unittest.mock import patch

from PIL import Image

from apps.desktop.scripts import windwalker as W
from datetime import UTC
from tests.waiting import async_wait_until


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
        sys.stdin = os.fdopen(r, encoding="utf-8-sig")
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
    def test_conversational_stop_prefix_split_across_packets(self):
        self.speak("Okay, please type stop sharing my screen.")
        self.assertFalse(self.s.stop.is_set())
        self.s.new_turn()
        self.speak("Okay,")
        self.speak(" stop sharing my screen.")
        self.assertTrue(self.s.stop.is_set())

    def test_stop_sharing_not_dictated_text(self):
        self.speak("Type the words stop sharing.")
        self.assertFalse(self.s.stop.is_set())
        self.s.new_turn()
        self.speak("Stop sharing my screen.")
        self.assertTrue(self.s.stop.is_set())

    def test_sharing_stop_transcript_fragments_cannot_resume_an_old_task(self):
        self.speak("Share in my screen.")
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

    def test_shortcut_aliases_canonicalize(self):
        for alias, expected in (("Control+Tab", "ctrl+Page_Down"), ("CTRL+SHIFT+TAB", "ctrl+Page_Up"), ("Enter", "return"), ("Win+R", "meta+r")):
            step = W.canonical_step({"action": "key", "key": alias})
            self.assertEqual(step["key"], expected)

    async def test_stale_speech_refused(self):
        self.speak()
        self.s.heard_at -= 9
        result = await self.s.execute(call("a", [LABEL]))
        # The model is told the real reason, so it cannot invent a security block.
        self.assertIn("Expired or invalid speech turn", result["error"])
        self.assertTrue(result["hint"])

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


class CrossTurn(Base):
    """Trace evidence-20261216-225202: turn 2 retyped turn 1's edit elsewhere."""

    TYPE = {"action": "type", "text": "apples and oranges"}

    def finish_turn(self):
        self.speak("in the text editor add a new last line that says apples and oranges")
        self.s.sent = [{"action": "key", "key": "end"}, dict(self.TYPE)]
        self.s.used = True
        self.s.new_turn()

    def test_prior_turn_text_not_retyped_by_unrelated_request(self):
        self.finish_turn()
        self.speak("In the file manager, create a new folder named Archive")
        steps = [{"action": "click", "x": 150, "y": 200}, dict(self.TYPE), {"action": "key", "key": "ctrl+s"}]
        self.assertEqual(self.s.requested_steps(call("x", steps)), [])
        self.assertEqual(self.s.batch_refusal, "Earlier request")

    def test_reusing_window_is_not_a_request_to_retype(self):
        self.finish_turn()
        self.speak("In the same window make a new folder")
        self.assertTrue(self.s.stale_edit([self.TYPE]))

    def test_shortcut_and_literal_are_complete(self):
        for words in ("press control A", "Ctrl+A", "type the letter a", "type A"):
            self.assertFalse(W.incomplete_instruction(words), words)
        for fragment in ("Create a.", "Create an", "Open an", "Move notes to", "Rename archive to"):
            self.assertTrue(W.incomplete_instruction(fragment), fragment)

    def test_deliberate_repetition_still_types(self):
        for words in ("type apples and oranges again", "Do that again", "add Apples and  Oranges here too"):
            with self.subTest(words=words):
                self.finish_turn()
                self.speak(words)
                self.assertEqual(self.s.requested_steps(call("x", [dict(self.TYPE)])), [self.TYPE])

    def test_stale_edit_compares_words_not_characters(self):
        # Dictating the earlier text again is explicit even without its punctuation.
        self.s.heard("x")
        self.s.sent = [{"action": "type", "text": "Hello, world!"}]
        self.s.new_turn()
        self.speak("type hello world in the subject line")
        self.assertFalse(self.s.stale_edit([{"action": "type", "text": "Hello, world!"}]))
        # A word that merely contains the earlier text does not ask for it.
        self.s.sent = [{"action": "type", "text": "cat"}]
        self.s.new_turn()
        self.speak("concatenate the two files and save")
        self.assertTrue(self.s.stale_edit([{"action": "type", "text": "cat"}]))
        self.assertTrue(self.s.stale_edit([{"action": "type", "text": "hello world"}]))

    def test_remember_turn_edits_only_carries_typed_text_forward(self):
        self.s.sent = [{"action": "key", "key": "end"}, {"action": "type", "text": "  Apples\tand oranges "}]
        self.s.remember_turn_edits()
        self.s.sent = []
        self.s.remember_turn_edits()
        self.assertEqual(self.s.prior_typed, ["apples and oranges"])

    def test_incomplete_ignores_stranded_prepositions_and_other_languages(self):
        for words in (
            "Open the file I was working with",
            "Switch to the window I copied that from",
            "Open the folder I moved it to",
            "Zamknij to",
            "Mach das Licht an",
            "Åpne fane to",
        ):
            self.assertFalse(W.incomplete_instruction(words), words)
        for words in ("rename it to", "Can you move it to", "I want to rename it to", "Create a.", "add a line that says"):
            self.assertTrue(W.incomplete_instruction(words), words)

    async def test_incomplete_request_waits_without_consuming_turn(self):
        self.speak("In the file manager, create a")
        r = await self.s.execute(call("a", [LABEL]))
        self.assertIn("Incomplete", r["error"])
        with patch.dict(os.environ, {"HUD_WINDWALKER_THINKING": ""}):
            await self.s.respond(call("a", [LABEL]), r)
        self.assertEqual(self.responses()[0].get("scheduling"), "SILENT")
        self.assertFalse(self.s.used)
        self.assertEqual(self.s.authorized, [])
        self.s.show_label = lambda op: None
        self.speak(" new folder named Archive")
        r = await self.s.execute(call("b", [LABEL]))
        self.assertEqual(r["delivered"], 1)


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

    async def test_wire_boundary_precedes_pause_filter_without_transcript_content(self):
        self.s.paused = True
        self.s.ws = FakeWS([{"serverContent": {
            "inputTranscription": {"text": "private words"}, "turnComplete": True,
            "waitingForInput": True, "interactionStatus": "IDLE", "generationComplete": True,
        }}])
        with patch.object(W, "log") as record, patch.object(W.trace, "transcript") as transcript:
            await self.s.receive()
        transcript.assert_not_called()
        record.assert_any_call("wire_turn", input_text=True, complete=True, interrupted=False,
                               paused=True, held=False, awaiting=self.s.await_speech, stopped=False,
                               waiting=True, generating=False, gen_complete=True)
        self.assertNotIn("private words", str(record.call_args_list))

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

    async def test_retirement_after_delivery_never_repeats_the_call(self):
        self.speak()
        delivered = a.Event()
        self.s.show_label = lambda op: delivered.set()
        request = call("confirmed", [LABEL])
        task = a.create_task(self.s.handle_call(request))
        await a.wait_for(delivered.wait(), 3)
        task.cancel()
        await a.gather(task, return_exceptions=True)
        self.assertIn("completed: label", self.s.checkpoint.text())
        self.assertIn("confirmed", self.s.answered)
        delivered.clear()
        await self.s.handle_call(request)
        self.assertFalse(delivered.is_set())

    async def test_parallel_calls_do_not_report_final_success_mid_queue(self):
        self.speak()
        self.s.show_label = lambda op: None
        await self.s.enqueue_calls({"functionCalls": [call("a", [label("one")]), call("b", [label("two")])]})
        for _ in range(2):
            await self.s.handle_call(self.s.queue.get_nowait())
        first, last = [item["response"] for item in self.responses()]
        self.assertEqual(first.get("pending"), 1)
        self.assertIn("Wait", first["note"])
        self.assertNotIn("pending", last)
        self.assertEqual(self.responses()[0].get("scheduling"), "SILENT")
        self.assertNotIn("scheduling", self.responses()[1])
        await self.s.handle_call(call("c", [label("two")]))
        self.assertEqual(self.responses()[2].get("scheduling"), "SILENT")
        self.s.chain = None  # initial error was already reported
        await self.s.handle_call(call("d", [label("three")]))
        self.assertEqual(self.responses()[3].get("scheduling"), "SILENT")

    async def test_speculative_speech_does_not_play_over_queued_input(self):
        W.SPEAK = self.s.live = True
        self.speak("Which page opened?")
        packet = {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": "AAAA"}}]}}}
        self.s.ws = FakeWS([{"toolCall": {"functionCalls": [call("a", [LABEL])]}}, packet])
        await self.s.receive()
        self.assertNotIn(("audio-play", "AAAA"), self.events)
        self.s.show_label = lambda op: None
        await self.s.handle_call(self.s.queue.get_nowait())
        self.s.ws = FakeWS([packet, {"serverContent": {"turnComplete": True}}, packet])
        await self.s.receive()
        self.assertEqual(self.events.count(("audio-play", "AAAA")), 1)

    async def test_turn_complete_is_not_the_end_of_the_action_window(self):
        self.s.live = True
        self.speak()
        await self.run_receive([{"serverContent": {"turnComplete": True}}])
        notice = ("action", "No action taken · try rephrasing")
        self.assertNotIn(notice, self.events)
        self.s.show_label = lambda op: None
        await self.s.handle_call(call("late", [LABEL]))
        self.s.check_no_action(self.s.heard_at + 10)
        self.assertNotIn(notice, self.events)
        self.s.new_turn()
        self.speak("put another label here")
        await self.run_receive([{"serverContent": {"turnComplete": True}}])
        for offset in (9, 10):
            self.s.check_no_action(self.s.heard_at + offset)
        self.assertEqual(self.events.count(notice), 1)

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



def label(text):
    return {**LABEL, "text": text}


class Followups(Base):
    """Multi-batch autonomy: follow-ups continue one spoken request."""

    def setUp(self):
        super().setUp()
        self.s.show_label = lambda op: None

    async def test_followup_needs_no_extra_speech(self):
        self.speak()
        first = await self.s.execute(call("a", [label("one")]))
        self.assertEqual(first["delivered"], 1)
        self.assertEqual(first["followups_left"], W.FOLLOWUP_BATCHES)
        self.assertIn("send ONLY the next steps", first["note"])
        second = await self.s.execute(call("b", [label("two")]))
        self.assertEqual(second["delivered"], 1)
        self.assertEqual(second["batch"], 2)
        self.assertEqual(len(self.s.authorized), 2)

    async def test_followup_not_bound_to_eight_second_speech_gate(self):
        self.speak()
        await self.s.execute(call("a", [label("one")]))
        self.s.heard_at -= 30  # speech long gone; chain is still live
        self.assertEqual((await self.s.execute(call("b", [label("two")])))["delivered"], 1)

    async def test_first_batch_still_needs_fresh_speech(self):
        self.speak()
        self.s.heard_at -= 9
        self.assertIn("Expired", (await self.s.execute(call("a", [LABEL])))["error"])

    async def test_followup_window_expires(self):
        self.speak()
        await self.s.execute(call("a", [label("one")]))
        self.s.chain["at"] -= W.FOLLOWUP_WINDOW + 1
        r = await self.s.execute(call("b", [label("two")]))
        self.assertEqual(r["delivered"], 0)
        self.assertIn("Follow-up expired", r["error"])
        self.assertIn("Do not retry", r["error"])
        self.assertTrue(r["hint"])

    async def test_followup_batches_bounded(self):
        self.speak()
        results = [
            await self.s.execute(call(f"c{i}", [label(f"t{i}")]))
            for i in range(W.FOLLOWUP_BATCHES + 2)
        ]
        delivered = [r["delivered"] for r in results]
        self.assertEqual(delivered, [1] * (W.FOLLOWUP_BATCHES + 1) + [0])
        self.assertIn("end your turn", results[-2]["note"])
        self.assertEqual(results[-2]["followups_left"], 0)
        self.assertIn("Follow-up limit", results[-1]["error"])

    async def test_repeated_batch_is_not_progress(self):
        self.speak()
        await self.s.execute(call("a", [label("one")]))
        await self.s.execute(call("b", [label("two")]))
        r = await self.s.execute(call("c", [label("one")]))
        self.assertEqual(r["delivered"], 0)
        self.assertIn("Repeated input skipped", r["error"])

    async def test_resent_prefix_is_trimmed(self):
        self.speak()
        await self.s.execute(call("a", [label("one")]))
        r = await self.s.execute(call("b", [label("one"), label("two")]))
        self.assertEqual(r["delivered"], 1)
        self.assertEqual(self.s.authorized[-1][0], [label("two")])

    async def test_cancellation_ends_chain(self):
        self.speak()
        await self.s.execute(call("a", [label("one")]))
        self.s.ws = FakeWS([{"toolCallCancellation": {"ids": ["zz"]}}])
        await self.s.receive()
        r = await self.s.execute(call("b", [label("two")]))
        self.assertEqual(r["delivered"], 0)
        self.assertIn("Replay blocked", r["error"])

    async def test_refusal_ends_chain(self):
        self.speak()
        await self.s.execute(call("a", [label("one")]))
        self.s.deny = True
        self.assertIn("error", await self.s.execute(call("b", [label("two")])))
        self.s.deny = False
        r = await self.s.execute(call("c", [label("three")]))
        self.assertIn("Replay blocked", r["error"])

    async def test_new_speech_starts_a_new_chain(self):
        self.speak()
        for i in range(W.FOLLOWUP_BATCHES + 1):
            await self.s.execute(call(f"c{i}", [label(f"t{i}")]))
        self.s.turn_open = False
        self.s.last_chunk -= 5
        self.speak("now another one")
        r = await self.s.execute(call("n", [label("fresh")]))
        self.assertEqual((r["delivered"], r["batch"]), (1, 1))

    async def test_stale_queued_call_never_runs(self):
        self.speak()
        stale = {**call("s", [label("one")]), "_epoch": self.s.epoch - 1}
        await self.s.handle_call(stale)
        [resp] = self.responses()
        self.assertEqual(resp["response"]["delivered"], 0)
        self.assertIn("Turn changed", resp["response"]["error"])
        self.assertEqual(self.s.authorized, [])

    async def test_resent_queued_or_cancelled_id_not_requeued(self):
        self.speak()
        self.s.cancelled.add("x")
        self.s.ws = FakeWS(
            [
                {"toolCall": {"functionCalls": [call("q", [label("one")])]}},
                {"toolCall": {"functionCalls": [call("q", [label("one")]), call("x", [LABEL])]}},
            ]
        )
        await self.s.receive()
        self.assertEqual(self.s.queue.qsize(), 1)

    async def test_delivery_is_not_success_and_observe_never_resends_input(self):
        from PIL import Image

        self.speak("Open a new window")
        self.s.recent = [Image.new("RGB", (320, 240), "black")]
        self.s.active = "1"
        delivered = []

        async def step(op, epoch):
            delivered.append(op)

        async def observe(epoch):
            self.s.frame += 1
            if self.s.frame == 2:
                self.s.active = "2"
                self.s.recent = [Image.new("RGB", (320, 240), "white")]
            return self.s.frame < 3

        self.s.step = step
        self.s.observe_after_action = observe
        key = {"action": "key", "key": "ctrl+n"}
        first = await self.s.execute(call("a", [key, {"action": "observe"}]))
        self.assertEqual(first["delivered"], 1)
        self.assertNotIn("Done", first["note"])
        self.assertEqual(first["screen"], "little_change")
        look = [{"action": "observe"}]
        second = await self.s.execute(call("b", look))
        self.assertEqual((second["delivered"], second["screen"]), (0, "window_changed"))
        self.assertNotIn("If unclear, observe", second["note"])
        self.assertEqual(second["observations_left"], 1)
        third = await self.s.execute(call("c", look))
        self.assertEqual(third["screen"], "unavailable")
        self.assertNotIn("Done", third["note"])
        stale = await self.s.execute(call("d", [{"action": "key", "key": "return"}]))
        self.assertEqual(stale["delivered"], 0)
        self.assertEqual(delivered, [key])
        self.assertEqual(len(self.s.authorized), 1)
        self.assertEqual(self.s.sent, [key])

    async def test_observes_after_input_only(self):
        self.speak()
        seen = []

        async def observe(epoch):
            seen.append(epoch)
            self.assertFalse(self.s.lock.locked())
            return True

        self.s.observe_after_action = observe
        r = await self.s.execute(call("a", [label("one")]))
        self.assertEqual(seen, [])  # annotations are not input
        self.assertNotIn("fresh_frame", r)

        async def step(op, epoch):
            pass

        self.s.validate = lambda op: None
        self.s.step = step
        r = await self.s.execute(call("b", [{"action": "key", "key": "tab"}]))
        self.assertEqual((r["delivered"], r["fresh_frame"]), (1, True))
        self.assertEqual(seen, [self.s.epoch])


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

    async def test_renew_retry_is_bound_to_one_segment_and_pause_cannot_spend(self):
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from apps.desktop.scripts import windwalker_live as live

        now = datetime.now(UTC)
        calls = []

        def api(method, path, json):
            calls.append((method, path, json))
            if len(calls) == 1:
                raise OSError("lost response")
            return {
                "session": dict(
                    id="gls_x",
                    segment=2,
                    expires_at=(now + timedelta(seconds=604)).isoformat(),
                    renew_from=(now + timedelta(seconds=544)).isoformat(),
                )
            }

        window = live.Window(1, time.monotonic() - 30, time.monotonic() + 4)
        with patch.object(self.s, "check_renewal", return_value=True):
            renewed = await live.renew(self.s, "/gls_x", window, api)
            self.assertEqual(renewed[1].number, 2)
            self.s.pause(True)
            self.assertIsNone(await live.renew(self.s, "/gls_x", window, api))
            self.s.pause(False)
            with patch.object(self.s, "check_renewal", return_value=False):
                with self.assertRaises(PermissionError):
                    await live.renew(self.s, "/gls_x", window, api)
        self.assertEqual(calls, [("POST", "/gls_x/renew", {"segment": 2})] * 2)

    async def test_reconnect_requires_new_speech_before_replayed_input(self):
        self.s.live = True
        self.s.await_speech = True
        self.s.ws = FakeWS(
            [
                {"serverContent": {"inputTranscription": {"text": "Click Next"}}},
                {"goAway": {"timeLeft": "12s"}},
            ]
        )
        await self.s.receive()
        self.assertEqual(self.s.turn_text, "")
        self.assertTrue(self.s.go_away.is_set())

    def test_windows(self):
        from datetime import datetime, timedelta
        from apps.desktop.scripts.windwalker_live import Window

        now = datetime.now(UTC)
        receipt = dict(
            id="gls_x",
            segment=1,
            expires_at=(now + timedelta(seconds=600)).isoformat(),
            renew_from=(now + timedelta(seconds=540)).isoformat(),
        )
        window = Window.parse(receipt, "gls_x", 1)
        self.assertAlmostEqual(window.end - time.monotonic(), 600, delta=2)
        self.assertGreaterEqual(window.rotate, window.renew)
        self.assertLess(window.rotate, window.end)
        for change in [
            dict(id="gls_y"),
            dict(segment=2),
            dict(expires_at="bad"),
            dict(renew_from=None),
            dict(expires_at=now.isoformat()),
        ]:
            with self.assertRaises(ValueError):
                Window.parse(receipt | change, "gls_x", 1)

    async def test_resumption_handle_invalidated_during_tool_call(self):
        self.s.ws = FakeWS(
            [{"sessionResumptionUpdate": {"resumable": True, "newHandle": "example"}}]
        )
        await self.s.receive()
        self.assertEqual(self.s.resume_handle, "example")
        self.s.ws = FakeWS([{"sessionResumptionUpdate": {"resumable": False}}])
        await self.s.receive()
        self.assertFalse(self.s.resume_handle)
        self.assertNotIn("example", W.logfile.getvalue())


class Billing(Base):
    """Nothing is bought before the desktop can be shared, and whatever is bought is settled."""

    def setUp(self):
        super().setUp()
        self.s.duplex.last = time.monotonic()  # Chromium delivered PCM
        image = Image.new("RGB", (64, 48), (9, 99, 199))
        buf = io.BytesIO()
        image.save(buf, "JPEG")
        self.shot = (base64.b64encode(buf.getvalue()).decode(), image, "7")
        self.s.private_frame = lambda: self.shot
        self.calls = []

    def gateway(self, create=None, fail_with=None):
        def api(method, path="", **kw):
            self.calls.append((method, path))
            if fail_with is not None:
                raise fail_with
            if method == "POST" and not path:
                return create() if create else {"session": {"id": "gls_x"}}
            return {"session": {"status": "closed"}}

        return patch.object(W, "api", api)

    def kinds(self):
        return [kind for kind, _ in self.events]

    def errors(self):
        return [text for kind, text in self.events if kind == "error"]

    async def serve(self, opened):
        watchdog = a.create_task(a.Event().wait())
        try:
            await self.s.serve(*opened, watchdog)
        finally:
            watchdog.cancel()

    async def test_unshareable_desktop_is_refused_before_any_charge(self):
        def unreadable():
            raise ValueError("Empty screen capture")

        for frame, text in [
            (lambda: None, "Hide sensitive windows before sharing your desktop."),
            (unreadable, W.capture_failure()),
            (lambda: ("bm90IGEganBlZw==", self.shot[1], "7"), W.capture_failure()),
        ]:
            self.events.clear()
            W.reported.clear()
            self.s.private_frame = frame
            with self.gateway():
                self.assertIsNone(await self.s.begin())
            self.assertEqual(self.calls, [])
            self.assertEqual(self.errors(), [text])
            self.assertNotIn("billable", self.kinds())

    async def test_billable_is_announced_as_soon_as_the_session_exists(self):
        with self.gateway():
            path, _, _ = await self.s.begin()
        self.assertEqual((path, self.calls), ("/gls_x", [("POST", "")]))
        self.assertEqual(self.kinds(), ["audio-open", "status", "status", "billable"])

    async def test_stop_during_create_closes_the_session_it_bought(self):
        release = threading.Event()

        def create():
            release.wait(5)
            return {"session": {"id": "gls_x"}}

        with self.gateway(create):
            task = a.create_task(self.s.begin())
            await async_wait_until(lambda: bool(self.calls), timeout=2)
            self.s.halt("stop")
            await a.sleep(0)
            self.assertFalse(task.done())  # an in-flight create is never abandoned at once
            release.set()
            await self.serve(await task)
        self.assertEqual(self.calls, [("POST", ""), ("POST", "/gls_x/close")])
        self.assertLess(self.kinds().index("billable"), self.kinds().index("closed"))
        self.assertEqual(self.errors(), [])

    async def test_stop_with_unknown_create_outcome_never_resends_and_says_so(self):
        release = threading.Event()
        with (
            self.gateway(lambda: release.wait(5) and {}),
            patch.object(W, "CREATE_GRACE", 0.1),
        ):
            task = a.create_task(self.s.begin())
            await async_wait_until(lambda: bool(self.calls), timeout=2)
            self.s.halt("stop")
            self.assertIsNone(await a.wait_for(task, 2))
            release.set()
        self.assertEqual(self.calls, [("POST", "")])
        self.assertEqual(self.errors(), [W.UNCONFIRMED_CREATE])

    async def test_offline_create_is_a_network_error_not_a_usage_scare(self):
        from requests.exceptions import ConnectTimeout, HTTPError

        with self.gateway(fail_with=ConnectTimeout()):
            self.assertIsNone(await self.s.begin())
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.errors(), [W.live_transport.failure_message(OSError())])
        denied = HTTPError(response=types.SimpleNamespace(status_code=402))
        self.events.clear(), self.calls.clear(), W.reported.clear()
        with self.gateway(fail_with=denied):
            self.assertIsNone(await self.s.begin())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.errors(), ["Not enough Nous credits · check your balance"])

    async def test_settlement_cannot_outlast_the_parent_kill_window(self):
        self.assertLess(W.SETTLE_SECONDS, 15)
        hang = threading.Event()

        def api(method, path="", **kw):
            hang.wait(20)
            raise OSError("late")

        self.s.halt("stop")
        began = time.monotonic()
        with patch.object(W, "api", api), patch.object(W, "SETTLE_SECONDS", 1.2):
            self.assertFalse(await self.s.close("/gls_x"))
        hang.set()
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual(self.events[-1], ("error", W.UNCONFIRMED_CLOSE))
        self.assertNotIn("closed", self.kinds())

    async def test_first_error_survives_generic_failure_and_unsettled_close(self):
        cause = "Hide sensitive windows before sharing your desktop."
        W.fail(cause)
        W.fail(W.live_transport.failure_message(RuntimeError("Live connection ended")))
        with (
            self.gateway(fail_with=OSError("down")),
            patch.object(W, "SETTLE_SECONDS", 0.2),
        ):
            self.assertFalse(await self.s.close("/gls_x"))
        self.assertEqual(self.errors(), [cause, f"{cause} · {W.UNCONFIRMED_CLOSE}"])

    async def test_cap_is_announced_once_even_when_the_stream_ends_first(self):
        async def stream(*args):
            return None

        with self.gateway(), patch.object(W.live_transport, "stream", stream):
            await self.serve(("/gls_x", {}, time.monotonic() + 60))
        self.assertEqual(self.errors(), [W.CAP_NOTICE])
        self.assertEqual(self.events[-1][0], "closed")

    def test_driver_refusal_reaches_the_parent_and_keeps_its_text(self):
        def start():
            raise RuntimeError(
                "macOS Accessibility and Screen Recording grants are required"
            )

        with patch.object(W, "setup_worker"):
            self.assertEqual(W.run(start), 1)
        self.assertIn("Accessibility and Screen Recording", self.errors()[-1])


class Parent(Base):
    """Losing the Desktop parent, or garbage from it, always ends in a stop."""

    def test_malformed_frame_cannot_swallow_stop(self):
        self.s.consume(b"mic not-a-frame\nstop\npause\n")
        self.assertTrue(self.s.stop.is_set())
        self.assertFalse(self.s.paused)

    async def test_closed_output_pipe_stops_instead_of_raising(self):
        class Gone:
            def write(self, _):
                raise OSError(22, "Invalid argument")  # Windows closed-pipe shape

            def flush(self):
                pass

        with patch.object(sys, "stdout", Gone()), patch.object(W, "parent_lost", False):
            self._emit("status", "Listening")
            self.assertTrue(W.parent_lost)
            await a.wait_for(self.s.deadman(), 2)
        self.assertTrue(self.s.stop.is_set())

    async def test_blocking_reader_delivers_commands_then_halts_on_a_dead_pipe(self):
        loop = a.get_running_loop()
        r, w = os.pipe()
        reader = threading.Thread(
            target=self.s.read_commands, args=(loop, r), daemon=True
        )
        reader.start()
        os.write(w, b"pause\n")
        await async_wait_until(lambda: self.s.paused, timeout=2)
        self.assertFalse(self.s.stop.is_set())
        os.close(w)
        await a.wait_for(self.s.stop.wait(), 2)
        os.close(r)
        self.s.stop.clear()
        await a.to_thread(self.s.read_commands, loop, r)  # read raises, as on Windows
        await a.wait_for(self.s.stop.wait(), 2)

    def test_action_whitespace_does_not_discard_valid_batch(self):
        self.assertEqual(W.canonical_step({"action": " key", "key": "Enter"}), {"action": "key", "key": "return"})

    def test_batch_decision_does_not_shadow_window_guard(self):
        self.s.requested_steps(call("a", [{"action": "click", "x": 600, "y": 300}]))
        self.assertTrue(callable(self.s.blocked))

    def test_reasoning_trial_changes_create_body_only_when_requested(self):
        for level in ("", "garbage", "LOW", "MINIMAL"):
            with patch.dict(os.environ, {"HUD_WINDWALKER_THINKING": level}):
                spec = W.session_spec()
                self.assertEqual(spec.get("thinking_level"), level if level in ("LOW", "MINIMAL") else None)

    def test_prompt_names_the_host_platform(self):
        def prompt(platform, wayland=""):
            with (
                patch.object(sys, "platform", platform),
                patch.dict(os.environ, {"WAYLAND_DISPLAY": wayland}),
            ):
                return W.session_spec()["system_instruction"]

        linux = prompt("linux")
        self.assertIn("Linux", linux)
        self.assertNotIn(W.NATIVE_CLICKS, linux)
        self.assertIn(W.NATIVE_CLICKS, prompt("linux", "wayland-0"))
        mac, windows = prompt("darwin"), prompt("win32")
        for text, name in ((mac, "macOS"), (windows, "Windows")):
            self.assertIn(name, text)
            self.assertIn(W.NATIVE_CLICKS, text)
        for text in (linux, mac, windows):
            self.assertNotRegex(text, "(?i)Evince|gedit|calculator|discord|chrome|edge|notepad|finder")
        self.assertIn("Command", mac)


if __name__ == "__main__":
    unittest.main()

"""Receipts separate attempted input from a verified outcome.

Dispatching a click, save or typing proves only that input was attempted.
No receipt may read as success; the outcome stays unverified until a fresh
post-input frame is observed, and evidence of a batch survives a late frame.
"""

import asyncio as a
import json
import unittest

from PIL import ImageDraw

from apps.desktop.scripts import windwalker as W
from tests.desktop.test_windwalker_action_evidence import canvas, click
from tests.desktop.test_windwalker_turns import Base, call

SUCCESS_WORDS = ("success", "succeeded", "already done", "were done", "completed", "worked")


def lit(image):
    after = image.copy()
    ImageDraw.Draw(after).rectangle((780, 430, 820, 470), fill=(240, 240, 240))
    return after


class Outcome(Base):
    def setUp(self):
        super().setUp()
        self.before = canvas()
        self.s.recent = [self.before]
        self.s.active = "1"
        self.sent = []

        async def step(op, epoch):
            self.sent.append(op)

        async def noop(op, epoch):
            return None

        self.s.step = step
        self.s.refresh_target = noop

    def frames(self, *shots):
        """observe_after_action returning each shot: an image is a fresh frame, None is stale."""
        shots = list(shots)

        async def observe(epoch):
            shot = shots.pop(0)
            if shot is None:
                return False
            self.s.frame += 1
            self.s.recent = [shot]
            return True

        self.s.observe_after_action = observe

    def assert_no_success_claim(self, receipt):
        # Warnings against assuming success are fine; asserting it is not.
        text = json.dumps(receipt).lower().replace("assume success", "")
        for word in SUCCESS_WORDS:
            self.assertNotIn(word, text, receipt)

    async def test_dispatched_click_is_attempted_not_verified(self):
        self.speak("Click the save button")
        self.frames(lit(self.before))
        r = await self.s.execute(call("a", [click(500, 500)]))
        self.assertEqual((r["delivered"], r["attempted"], r["verified"]), (1, 1, False), r)
        self.assertEqual(r["outcome"], "unverified")
        self.assert_no_success_claim(r)

    async def test_tab_selection_proof_is_step_local_not_task_success(self):
        from tests.desktop.test_windwalker_tabs import NativeIntegration, Reader, tab
        from unittest.mock import patch
        import os
        import sys
        self.enterContext(patch.dict(os.environ, {"HUD_OWNER_PID": "998877"}))

        reader = Reader({10: ([tab("Work", selected=True), tab("Travel")], [])})
        screen = NativeIntegration().native(reader)
        self.speak("Focus Travel and then scroll down")
        self.frames(self.before)
        async def step(op, epoch):
            if op["action"] == "focus":
                with patch.object(sys, "platform", "win32"):
                    return screen.act(op, 0)
        self.s.step = step
        r = await self.s.execute(call("a", [{"action": "focus", "text": "Travel"},
                                           {"action": "scroll", "direction": "down"}]))
        self.assertEqual(r.get("verified_tab_steps"), [1], r)
        self.assertFalse(r["verified"])
        self.assertNotIn("Travel", json.dumps(r))
        self.assertNotEqual(r["outcome"], "no_visible_effect")

    async def test_tab_then_field_focus_replans_from_destination(self):
        from apps.desktop.scripts.windwalker_tabs import SelectedTabWindow
        self.speak("Switch to the Budget tab. Set the project name to Blue Orchard.")
        self.frames(self.before)
        async def step(op, epoch):
            if op["action"] == "focus":
                raise ValueError("No window")
            return SelectedTabWindow(10)
        self.s.step = step
        r = await self.s.execute(call("tab", [click(888, 14),
            {"action": "focus", "target": "Project name", "x": 496, "y": 485},
            {"action": "type", "text": "Blue Orchard"}]))
        self.assertEqual(r["outcome"], "tab_selected", r)
        self.assertEqual(r["not_attempted"], 2)
        self.assertIn("destination", r["note"])

    async def test_reconfirmed_current_tab_does_not_discard_followup_field_steps(self):
        from apps.desktop.scripts.windwalker_tabs import SelectedTabWindow, UnchangedTabWindow
        self.speak("Switch to the Budget tab. Set the project name to Blue Orchard.")
        self.frames(self.before, self.before)
        results = iter([SelectedTabWindow(1), UnchangedTabWindow(1), None, None, None])
        async def step(op, epoch):
            self.sent.append(op["action"])
            return next(results)
        self.s.step = step
        await self.s.execute(call("tab", [click(787, 14)]))
        r = await self.s.execute(call("edit", [click(785, 15), click(450, 472),
            {"action": "type", "text": "Blue Orchard"}, click(362, 530)]))
        self.assertEqual(self.sent, ["click", "click", "click", "type", "click"], r)
        self.assertEqual(r["verified_tab_steps"], [1])
        self.assertFalse(r["verified"])

    async def test_single_verified_switch_does_not_invite_another_click(self):
        from apps.desktop.scripts.windwalker_tabs import SelectedTabWindow
        self.speak("Switch to the Harbor tab")
        self.frames(self.before)
        async def step(op, epoch):
            return SelectedTabWindow(10)
        self.s.step = step
        req = call("tab", [click(114, 14)])
        r = await self.s.execute(req)
        await self.s.respond(req, r)
        wire = self.responses()[-1]["response"]
        self.assertEqual(wire["outcome"], "tab_selected")
        self.assertTrue(wire["verified"])
        self.assertNotIn("Verify the specific effect", wire["note"])
        self.assertIn("Do not click", wire["note"])

    async def test_no_fresh_frame_leaves_outcome_unknown(self):
        self.speak("Save the file")
        self.frames(None)
        r = await self.s.execute(call("a", [{"action": "key", "key": "ctrl+s"}]))
        self.assertEqual((r["attempted"], r["verified"], r["outcome"]), (1, False, "unknown"), r)
        self.assert_no_success_claim(r)

    async def test_fresh_frame_without_any_change_flags_no_visible_effect(self):
        self.speak("Click the save button")
        self.frames(self.before.copy())
        r = await self.s.execute(call("a", [click(500, 500)]))
        self.assertEqual(r["outcome"], "no_visible_effect", r)
        self.assertFalse(r["verified"])
        self.assertIn("not take effect", r["note"])

    async def test_late_frame_keeps_evidence_for_the_unobserved_batch(self):
        self.speak("Click the save button")
        self.frames(None, lit(self.before))
        first = await self.s.execute(call("a", [click(500, 500)]))
        self.assertEqual(first["outcome"], "unknown")
        look = await self.s.execute(call("b", [{"action": "observe"}]))
        self.assertEqual((look["delivered"], look["attempted"]), (0, 0), look)
        self.assertEqual(look["evidence"]["targets"][0]["near"], "changed", look)
        self.assertEqual(look["outcome"], "unverified")
        self.assertEqual(self.sent, [click(500, 500)])

    async def test_queued_note_keeps_the_verification_instruction(self):
        self.speak("Click the save button")
        self.frames(lit(self.before))
        r = await self.s.execute(call("a", [click(500, 500)]))
        self.s.queue.put_nowait(call("z", [click(1, 1)]))
        await self.s.respond(call("a", [click(500, 500)]), r)
        sent = self.responses()[-1]["response"]
        self.assertEqual((sent["outcome"], sent["verified"]), ("unverified", False))
        self.assertIn("Verify", sent["note"])

    async def test_replay_receipts_do_not_say_the_work_was_done(self):
        self.assert_no_success_claim(W.refusal("Replayed batch"))
        self.s.batch_refusal = "Already done"
        r = self.s.rejected_steps(True)
        self.assertEqual((r["delivered"], r["verified"], r["outcome"]), (0, False, "unknown"), r)
        self.assert_no_success_claim(r)

    async def test_driver_break_after_input_keeps_attempted_text(self):
        self.speak("Type hello world")
        self.s.step = W.Session.step.__get__(self.s)
        def act(op, epoch):
            self.sent.append(op)
            self.s.acted_at = 123.0
            raise RuntimeError("lost driver after typing")
        self.s.act = act
        r = await self.s.execute(call("a", [{"action": "type", "text": "hello world"}]))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((r["attempted"], r["delivered"], r["outcome"]), (1, 0, "uncertain"), r)
        self.assertIn("hello world", self.s.attempted)
        self.assertNotIn("lost driver", json.dumps(r))

    async def test_timed_out_step_is_uncertain_not_failed(self):
        self.speak("Type hello world")
        async def step(op, epoch):
            fut = a.ensure_future(a.sleep(0))
            await fut
            self.s.inflight = fut
            raise ValueError("Timed out")

        self.s.step = step
        r = await self.s.execute(call("a", [{"action": "type", "text": "hello world"}]))
        self.assertEqual((r["delivered"], r["attempted"], r["verified"]), (0, 1, False), r)
        self.assertEqual(r["outcome"], "uncertain")
        self.assertNotIn("Input failed", json.dumps(r))

    async def test_partial_batch_reports_attempted_steps_unverified(self):
        self.speak("Click save then type hello")
        calls = []

        async def step(op, epoch):
            calls.append(op)
            if len(calls) == 2:
                raise ValueError("Protected window")

        self.s.step = step
        self.frames(lit(self.before))
        r = await self.s.execute(call("a", [click(500, 500), {"action": "type", "text": "hello"}]))
        self.assertEqual(r["delivered"], 1, r)
        self.assertGreaterEqual(r["attempted"], 1)
        self.assertEqual((r["verified"], r["outcome"]), (False, "partial"))
        self.assert_no_success_claim(r)

    async def test_partial_error_observes_without_reopening_input(self):
        self.speak("Scroll down and click the button")
        async def step(op, epoch):
            self.sent.append(op)
            if len(self.sent) == 2:
                raise RuntimeError("driver lost its window")
        self.s.step = step
        self.frames(lit(self.before))
        r = await self.s.execute(call("a", [{"action": "scroll", "direction": "down"}, click(500, 500)]))
        self.assertTrue(r.get("fresh_frame"), r)
        self.assertEqual((r["frame"], r["outcome"], r["verified"]), (self.s.frame, "partial", False))
        self.assertIsNone(self.s.chain)
        again = await self.s.execute(call("b", [click(123, 456)]))
        self.assertEqual(again["delivered"], 0)
        self.assertEqual(len(self.sent), 2)

    async def test_refusal_before_input_attempts_nothing(self):
        self.speak("Click the save button")
        self.s.deny = True
        r = await self.s.execute(call("a", [click(500, 500)]))
        self.assertEqual((r["delivered"], r["attempted"], r["outcome"]), (0, 0, "not_attempted"), r)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()

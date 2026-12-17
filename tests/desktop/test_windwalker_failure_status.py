"""A refused input need not be a policy denial or proof of completion."""
import unittest
from unittest.mock import Mock, patch

from apps.desktop.scripts import windwalker as W


class FailureStatus(unittest.TestCase):
    def fail_step(self, exc, n):
        session = Mock()
        with patch.object(W, "emit") as emit:
            result = W.Session.failed_batch(session, {}, [{"action": "key"}] * (n + 1), n, None, exc)
        return result, emit.call_args.args[1]

    def test_window_capture_after_partial_dispatch(self):
        receipt, message = self.fail_step(RuntimeError(
            "cua-driver get_window_state failed: No window with window_id 65834 exists. private"), 2)
        self.assertEqual(receipt["delivered"], 2)
        self.assertIn("2", message)
        self.assertIn("window", message.lower())
        self.assertNotIn("private", str(receipt) + message)
        self.assertNotIn("blocked", message.lower())
        self.assertNotIn("RuntimeError", str(receipt) + message)

    def test_stop_is_not_a_policy_block(self):
        _, message = self.fail_step(ValueError("Stopped"), 0)
        self.assertEqual(message, "Stopped")

    def test_quiet_mode_gives_a_spoken_recovery_path(self):
        for reason, phrase in (("Ambiguous tab", "Which tab?"), ("Tab not found", "title"),
                               ("Tab not confirmed", "check")):
            with self.subTest(reason=reason):
                _, message = self.fail_step(ValueError(reason), 0)
                self.assertIn(phrase, message)
                self.assertNotIn("blocked", message.lower())
        _, message = self.fail_step(ValueError("Ambiguous tab"), 1)
        self.assertIn("1 step sent", message)
        self.assertIn("Which tab?", message)

    def test_repeat_never_asserts_success(self):
        receipt, message = self.fail_step(ValueError("Replayed batch"), 0)
        self.assertNotIn("already done", str(receipt))
        self.assertIn("repeat", message.lower())

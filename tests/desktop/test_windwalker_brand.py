"""Hermes Windwalker branding: the vendor is named only where the user's own key and billing are."""

import ast
import re
import unittest
from pathlib import Path

from apps.desktop.scripts import windwalker as W

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "apps/desktop/scripts"
VENDOR = re.compile(r"gemini|google", re.IGNORECASE)
# Wire identifiers the worker must keep sending; never shown to the user.
WIRE = re.compile(r"^(?:https?|wss)://|^(?:models/)?gemini-[0-9a-z.-]+$")
# Direct-key setup: the user must know whose key and bill this is.
DISCLOSURE = re.compile(r"API key|GEMINI_API_KEY|GOOGLE_API_KEY|billing|[.]dpapi")


def literals(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    # Docstrings are developer notes, never sent to the HUD.
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    for node in ast.walk(tree):
        if id(node) in docs:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))


class Brand(unittest.TestCase):
    def test_persona_answers_identity_as_hermes_windwalker(self):
        text = W.session_spec()["system_instruction"]
        self.assertIn("You are Hermes Windwalker", text)
        self.assertNotRegex(text, VENDOR)
        # Product identity is separate from the backend model.
        self.assertRegex(text, r"(?i)asked who you are")
        self.assertIn("Nous Research", text)

    def test_tool_schema_is_unbranded(self):
        spec = W.session_spec()
        self.assertNotRegex(repr(spec["tools"]), VENDOR)

    def test_worker_strings_are_unbranded(self):
        # Every literal in the worker modules whose text can reach the HUD
        # (emit/fail/status/error/refusal hints/failure messages). The intent
        # module only matches screen text, so its regexes are not user copy.
        files = ["windwalker.py", "windwalker_live.py", "live_hud.py", "windwalker_audio.py",
                 "windwalker_checkpoint.py", "windwalker_native.py", "windwalker_screen.py",
                 "windwalker_win32.py", "windwalker_superkey.py", "windwalker_ping.py"]
        leaks = [
            (name, s)
            for name in files
            for s in literals(SCRIPTS / name)
            if VENDOR.search(s) and not WIRE.search(s) and not DISCLOSURE.search(s)
        ]
        self.assertEqual(leaks, [])

    def test_failure_messages_are_unbranded(self):
        from apps.desktop.scripts import windwalker_live as L

        class Resp:
            def __init__(self, code):
                self.status_code = code

        class HTTPFailure(OSError):
            def __init__(self, code):
                super().__init__("wss://generativelanguage.googleapis.com refused")
                self.response = Resp(code) if code else None

        for code in (None, 401, 402, 403, 429, 500, 503):
            exc = HTTPFailure(code)
            text = L.failure_message(exc)
            self.assertTrue(not VENDOR.search(text) or DISCLOSURE.search(text), text)

    def test_in_app_doc_names_the_key_it_needs(self):
        self.assertIn("GEMINI_API_KEY", (ROOT / "apps/desktop/WINDWALKER.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
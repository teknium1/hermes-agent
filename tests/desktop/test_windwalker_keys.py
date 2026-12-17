"""Windwalker key grammar: any ordinary key or chord, syntax-validated, risky ones approved."""

import unittest
from types import SimpleNamespace

from apps.desktop.scripts import windwalker as W
from apps.desktop.scripts.windwalker_intent import approval_summary, key_risk
from apps.desktop.scripts.windwalker_native import translate_key
from apps.desktop.scripts.windwalker_screen import DesktopScreen


class CanonicalKey(unittest.TestCase):
    def test_ordinary_keys_and_chords(self):
        cases = {
            "a": "a", "Z": "z", "7": "7", "F1": "f1", "f12": "f12", "F24": "f24",
            "Left": "left", "ArrowUp": "up", "down_arrow": "down", "\u2192": "right",
            "Enter": "return", "esc": "escape", "Del": "delete", "Insert": "insert",
            "PgUp": "pageup", "Page_Down": "pagedown", "space": "space",
            "ctrl+s": "ctrl+s", "Cmd+S": "ctrl+s", "command+shift+p": "ctrl+shift+p",
            "shift+ctrl+t": "ctrl+shift+t", "Option+Left": "alt+left",
            "ctrl-alt-t": "ctrl+alt+t", "alt + f4": "alt+f4", "Super+E": "meta+e",
            "ctrl++": "ctrl+plus", "ctrl+-": "ctrl+minus", "ctrl+=": "ctrl+equal",
            "ctrl+/": "ctrl+slash", "ctrl+[": "ctrl+bracketleft", "shift+f10": "shift+f10",
            "ctrl+shift+alt+meta+k": "ctrl+alt+shift+meta+k",
            "ctrl+Page_Down": "ctrl+Page_Down", "ctrl+tab": "ctrl+Page_Down",
            "alt": "alt", "Shift": "shift",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(W.canonical_key(raw), expected)

    def test_canonical_form_is_a_fixed_point(self):
        for raw in ("Cmd+Shift+Z", "alt+f4", "ctrl+Page_Up", "meta+l", "ctrl+plus", "f5"):
            once = W.canonical_key(raw)
            self.assertEqual(W.canonical_key(once), once)

    def test_rejects_malformed_and_injection(self):
        for raw in (
            "", "   ", None, 5, "ctrl+", "+ctrl", "ctrl+ctrl+a", "cmd+ctrl+a", "ctrl+a+b",
            "a+ctrl", "ctrl+shift", "hello", "f25", "f0", "ctrl+s; rm -rf /",
            "ctrl+$(reboot)", "key super", "ctrl+a\nreturn", "ctrl\tc", "ctrl+\u00e9",
            "x" * 60, "--window 1 return", "ctrl+a && ls",
        ):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, "Invalid key"):
                    W.canonical_key(raw)

    def test_canonical_step_leaves_bad_keys_for_validation(self):
        op = {"action": "key", "key": "ctrl+s; reboot"}
        self.assertEqual(W.canonical_step(op), op)
        self.assertEqual(W.canonical_step({"action": "key", "key": "Ctrl+W"})["key"], "ctrl+w")

    def test_schema_has_no_key_enum(self):
        spec = W.session_spec()
        text = repr(spec)
        self.assertNotIn("'enum': " + repr(W.keys), text)


class Translate(unittest.TestCase):
    def test_any_chord_translates(self):
        self.assertEqual(translate_key("ctrl+shift+p", "linux"), "ctrl+shift+p")
        self.assertEqual(translate_key("alt+f4", "win32"), "alt+f4")
        self.assertEqual(translate_key("f11", "win32"), "f11")
        self.assertEqual(translate_key("ctrl+Page_Up", "linux"), "ctrl+pageup")
        self.assertEqual(translate_key("ctrl+shift+p", "darwin"), "cmd+shift+p")
        self.assertEqual(translate_key("alt+left", "darwin"), "option+left")
        self.assertEqual(translate_key("meta+tab", "darwin"), "ctrl+tab")
        self.assertEqual(translate_key("ctrl+backspace", "darwin"), "cmd+delete")
        self.assertEqual(translate_key("delete", "darwin"), "forwarddelete")
        self.assertEqual(translate_key("ctrl+q", "darwin"), "cmd+q")

    def test_refuses_what_the_backend_cannot_express(self):
        for key, platform in (("meta+r", "win32"), ("meta+l", "linux"), ("alt", "darwin"),
                              ("Ctrl+S", "linux"), ("ctrl+s; ls", "linux"), ("bogus", "darwin")):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    translate_key(key, platform)


class ScreenValidate(unittest.TestCase):
    def screen(self):
        s = DesktopScreen.__new__(DesktopScreen)
        s.runtime = SimpleNamespace(ops=["key"], keys=["return"], canonical_key=W.canonical_key)
        return s

    def test_any_wellformed_key_passes_and_is_canonicalized(self):
        s = self.screen()
        for raw, expected in (("ctrl+shift+t", "ctrl+shift+t"), ("F5", "f5"), ("Cmd+K", "ctrl+k"),
                              ("shift+left", "shift+left"), ("alt+f4", "alt+f4")):
            op = {"action": "key", "key": raw}
            s.validate(op)
            self.assertEqual(op["key"], expected)

    def test_rejects_bad_syntax_and_bare_modifiers(self):
        s = self.screen()
        for raw in ("ctrl+s && reboot", "alt", "ctrl+shift", "notakey"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    s.validate({"action": "key", "key": raw})

    def test_runtime_without_grammar_falls_back(self):
        s = self.screen()
        s.runtime = SimpleNamespace(ops=["key"], keys=["return"])
        op = {"action": "key", "key": "ctrl+shift+n"}
        s.validate(op)
        self.assertEqual(op["key"], "ctrl+shift+n")


class Approvals(unittest.TestCase):
    def test_consequential_shortcuts_need_approval(self):
        for key in ("alt+f4", "ctrl+q", "ctrl+w", "shift+delete", "ctrl+return",
                    "meta+r", "meta+l", "ctrl+alt+delete", "ctrl+shift+escape"):
            with self.subTest(key=key):
                self.assertIsNotNone(key_risk(key))
                summary = approval_summary([{"action": "key", "key": key}], "do the thing")
                self.assertIn(f"Press {key}", summary)

    def test_ordinary_shortcuts_run_without_approval(self):
        for key in ("ctrl+c", "ctrl+shift+t", "f5", "left", "shift+right", "ctrl+f", "escape", "ctrl+plus"):
            with self.subTest(key=key):
                self.assertIsNone(key_risk(key))
                self.assertIsNone(approval_summary([{"action": "key", "key": key}], "go to the next tab"))


if __name__ == "__main__":
    unittest.main()

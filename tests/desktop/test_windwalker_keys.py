"""Windwalker key grammar: any ordinary key or chord, syntax-validated, risky ones approved."""

import unittest
from types import SimpleNamespace

from apps.desktop.scripts import windwalker as W
from apps.desktop.scripts.windwalker_intent import approval_summary, key_risk
from apps.desktop.scripts.windwalker_native import translate_key
from apps.desktop.scripts.windwalker_screen import DesktopScreen


class CanonicalKey(unittest.TestCase):
    def test_partial_edit_cannot_start_a_select_all_even_in_a_separate_call(self):
        request = "Actually. Change that. Last line to say Reports. Final. And save. The file. Again."
        def key(name):
            return W.canonical_step({"action": "key", "key": name})

        for name in ("ctrl+a", "cmd+a"):
            steps = [key(name), key("backspace"), {"action": "type", "text": "Reports Final"}, key("ctrl+s")]
            for batch in (steps, steps[:1]):
                with self.assertRaisesRegex(ValueError, "Select all exceeds edit scope"):
                    approval_summary(batch, request)
        self.assertIsNone(approval_summary([key("ctrl+end"), key("shift+home")], request))
        self.assertIsNone(approval_summary(steps, "Replace the entire document with one line of text"))
        self.assertIsNone(approval_summary([key("ctrl+a"), key("ctrl+c")], "Select all words and copy them"))

    def test_select_all_distinguishes_source_scope_from_output_length(self):
        select = [{"action": "key", "key": "ctrl+a"}]
        for request in ("In the text editor replace the whole document with exactly one line",
                        "Rewrite the entire document in three paragraphs"):
            self.assertIsNone(approval_summary(select, request))
        for request in ("Select all words in the first paragraph only", "Replace the title only",
                        "Change one line, don't replace the whole document"):
            with self.assertRaisesRegex(ValueError, "Select all exceeds edit scope"):
                approval_summary(select, request)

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


class SuperKeyRouting(unittest.TestCase):
    X11 = {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}

    def test_routing_by_platform(self):
        from apps.desktop.scripts import windwalker_superkey as sk

        self.assertTrue(sk.needs_native("meta+r", "win32"))
        self.assertTrue(sk.needs_native("meta+l", "linux"))
        self.assertFalse(sk.needs_native("meta+tab", "darwin"))
        self.assertFalse(sk.needs_native("ctrl+r", "win32"))
        for key in ("ctrl+a", "ctrl+s", "ctrl+end", "ctrl+home", "ctrl+shift+left", "shift+pagedown"):
            self.assertTrue(sk.needs_native(key, "win32"))
            self.assertFalse(sk.needs_native(key, "linux"))
            self.assertFalse(sk.needs_native(key, "darwin"))
        self.assertFalse(sk.needs_native("end", "win32"))
        self.assertTrue(sk.supported("win32"))
        self.assertTrue(sk.supported("linux", self.X11))
        self.assertFalse(sk.supported("linux", {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"}))
        self.assertFalse(sk.supported("linux", {"DISPLAY": ":0", "XDG_SESSION_TYPE": "wayland"}))
        self.assertFalse(sk.supported("linux", {}))
        self.assertFalse(sk.supported("freebsd", self.X11))

    def test_direct_edit_requires_an_ordinary_writable_text_control(self):
        from apps.desktop.scripts.windwalker_win32 import editable_class

        for name in ("Edit", "RichEditD2DPT", "RICHEDIT50W"):
            self.assertTrue(editable_class(name, 0x10000000))
            for style in (0x20, 0x800, 0x08000000):
                self.assertFalse(editable_class(name, style))
        self.assertFalse(editable_class("EditorPane", 0))

    def test_windows_sendinput_vks(self):
        from apps.desktop.scripts import windwalker_superkey as sk

        sent = []
        self.assertEqual(sk.send("meta+r", "win32", send_input=sent.append), "sendinput")
        self.assertEqual(sent, [[0x5B, ord("R")]])
        self.assertEqual(sk.win_vks("ctrl+shift+meta+left"), [0x11, 0x10, 0x5B, 0x25])
        self.assertEqual(sk.win_vks("meta+f12"), [0x5B, 0x7B])
        self.assertEqual(sk.win_vks("meta"), [0x5B])

    def test_x11_xdotool_argv(self):
        from apps.desktop.scripts import windwalker_superkey as sk

        calls = []
        self.assertEqual(sk.send("meta+e", "linux", self.X11, run=calls.append), "xdotool")
        self.assertEqual(calls, [["xdotool", "key", "--clearmodifiers", "super+e"]])
        self.assertEqual(sk.x11_combo("alt+meta+pagedown"), "alt+super+Next")
        self.assertEqual(sk.x11_combo("meta+f1"), "super+F1")

    def test_refusals(self):
        from apps.desktop.scripts import windwalker_superkey as sk

        never = lambda *a: self.fail("delivered")
        wayland = {"DISPLAY": ":0", "WAYLAND_DISPLAY": "w"}
        for key, platform, env in (("meta+r", "linux", wayland), ("ctrl+r", "win32", None),
                                   ("meta+tab", "darwin", None), ("Win+R", "win32", None),
                                   ("meta+r; reboot", "linux", self.X11)):
            with self.subTest(key=key, platform=platform):
                with self.assertRaises(ValueError):
                    sk.send(key, platform, env, run=never, send_input=never)

    def test_screen_routes_meta_to_helper_and_others_to_trycua(self):
        from unittest.mock import patch
        from apps.desktop.scripts import windwalker_superkey as sk

        s = DesktopScreen.__new__(DesktopScreen)
        trycua = []
        s.b = SimpleNamespace(key=lambda k, **kw: trycua.append(k) or SimpleNamespace(ok=True))
        with patch.object(sk.sys, "platform", "linux"), patch.object(sk, "send") as send:
            self.assertTrue(s.press("meta+r", {}).ok)
            send.assert_called_once_with("meta+r")
            s.press("ctrl+r", {})
        self.assertEqual(trycua, ["ctrl+r"])

    def test_screen_validate_meta_depends_on_support(self):
        from unittest.mock import patch
        from apps.desktop.scripts import windwalker_screen as ws
        from apps.desktop.scripts import windwalker_superkey as sk

        s = DesktopScreen.__new__(DesktopScreen)
        s.runtime = SimpleNamespace(ops=["key"], keys=[], canonical_key=W.canonical_key)
        with patch.object(ws.sys, "platform", "linux"):
            with patch.object(sk, "supported", return_value=True):
                op = {"action": "key", "key": "Win+R"}
                s.validate(op)
                self.assertEqual(op["key"], "meta+r")
            with patch.object(sk, "supported", return_value=False):
                with self.assertRaisesRegex(ValueError, "Key not allowed"):
                    s.validate({"action": "key", "key": "meta+r"})

    def test_meta_still_requires_approval(self):
        for key in ("meta", "meta+r", "meta+l", "ctrl+meta+d"):
            self.assertEqual(key_risk(key), "System shortcut")
            self.assertTrue(approval_summary([{"action": "key", "key": key}], "open run").startswith("System shortcut"))


if __name__ == "__main__":
    unittest.main()

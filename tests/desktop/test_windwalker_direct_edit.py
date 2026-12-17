"""Windows direct Edit insertion and native chord delivery, driven through a fake user32."""

import unittest

from apps.desktop.scripts import windwalker_superkey as sk
from apps.desktop.scripts.windwalker_win32 import replace_selection

WID, EDIT, PID = 0x100, 0x200, 42


class FakeUser32:
    def __init__(self, style=0x50000000, password_char=0, replace_ok=True):
        self.style, self.password_char, self.replace_ok = style, password_char, replace_ok
        self.sent = []  # EM_REPLACESEL payloads
        self.on_guard = None

    def GetGUIThreadInfo(self, _tid, ref):
        ref._obj.active, ref._obj.focus = WID, EDIT
        return 1

    def GetClassNameW(self, _hwnd, buf, _n):
        buf.value = "Edit"
        return 4

    def GetWindowLongW(self, _hwnd, _index):
        return self.style

    def GetWindowThreadProcessId(self, _hwnd, ref):
        ref._obj.value = PID
        return 1

    def IsChild(self, _parent, _child):
        return 1

    def IsWindowVisible(self, _hwnd):
        return 1

    def SendMessageTimeoutW(self, _hwnd, msg, _wp, lp, _flags, _ms, ref):
        if msg == 0xD2:  # EM_GETPASSWORDCHAR
            ref._obj.value = self.password_char
            return 1
        if msg == 0xD5:  # EM_GETLIMITTEXT
            ref._obj.value = getattr(self, "limit", 32767)
            return 1
        if not self.replace_ok:
            return 0
        self.sent.append(lp.value)
        return 1


class DirectEdit(unittest.TestCase):
    def run_replace(self, user, text="hello", last_error=lambda: 0):
        return replace_selection(WID, PID, text, lambda: user.on_guard and user.on_guard(),
                                 user=user, last_error=last_error)

    def test_mask_enabled_during_length_probe_prevents_insert(self):
        class MaskOnLimit(FakeUser32):
            def SendMessageTimeoutW(self, *args, **kwargs):
                result = super().SendMessageTimeoutW(*args, **kwargs)
                msg = args[1] if len(args) > 1 else kwargs["msg"]
                if msg == 0xD5:
                    self.password_char = ord("*")
                return result

        user = MaskOnLimit()
        with self.assertRaisesRegex(ValueError, "Protected window"):
            self.run_replace(user)
        self.assertEqual(user.sent, [])

    def test_inserts_only_into_a_writable_non_password_edit_rechecked_after_guard(self):
        user = FakeUser32()
        self.assertTrue(self.run_replace(user))
        self.assertEqual(user.sent, ["hello"])
        for setup in (lambda u: setattr(u, "password_char", ord("*")),       # RichEdit-style mask
                      lambda u: setattr(u, "style", u.style | 0x20),           # ES_PASSWORD
                      lambda u: setattr(u, "style", u.style | 0x800)):         # ES_READONLY
            for during_guard in (False, True):
                user = FakeUser32()
                if during_guard:
                    user.on_guard = lambda u=user, s=setup: s(u)
                else:
                    setup(user)
                with self.assertRaisesRegex(ValueError, "Protected window"):
                    self.run_replace(user)
                self.assertEqual(user.sent, [])
        for unsafe in ("", "a\x00b", "line\nbreak"):
            user = FakeUser32()
            self.assertRaises(ValueError, self.run_replace, user, unsafe)
            self.assertEqual(user.sent, [])

    def test_reject_oversized_insert_and_stop_during_final_probe(self):
        user = FakeUser32()
        user.limit = 4
        with self.assertRaises(ValueError):
            self.run_replace(user)
        user.limit = 100
        checks = iter([True, False])

        def stop():
            if not next(checks):
                raise ValueError("Stopped")

        user.on_guard = stop
        with self.assertRaisesRegex(ValueError, "Stopped"):
            self.run_replace(user)
        self.assertFalse(user.sent)

    def test_timeout_is_reported_as_possibly_landed_not_as_a_clean_failure(self):
        self.assertRaisesRegex(ValueError, "^Timed out$", self.run_replace,
                               FakeUser32(replace_ok=False), "hi", lambda: 1460)
        self.assertRaisesRegex(ValueError, "^Input unavailable$", self.run_replace,
                               FakeUser32(replace_ok=False), "hi", lambda: 5)


class NativeChord(unittest.TestCase):
    def test_short_sendinput_releases_held_modifiers_without_repressing(self):
        vks = sk.win_vks("ctrl+shift+left")
        calls = []
        sk.deliver_win(vks, lambda ev: calls.append(ev) or len(ev))
        self.assertEqual(len(calls), 1)  # full delivery: one batch, no extra events
        calls.clear()
        with self.assertRaisesRegex(ValueError, "Input unavailable"):
            sk.deliver_win(vks, lambda ev: calls.append(ev) or 2)  # only ctrl+shift down landed
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(flag & 0x0002 for _, flag in calls[1]))  # releases only
        self.assertEqual([vk for vk, _ in calls[1]], list(reversed(vks[:2])))
        self.assertEqual(sk.win_events([0x25]), [(0x25, 0x0001), (0x25, 0x0003)])  # extended arrow


if __name__ == "__main__":
    unittest.main()

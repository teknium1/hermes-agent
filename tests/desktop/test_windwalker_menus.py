"""Windwalker choosing an item in an open Windows context menu. Display-free: TryCUA and Win32 faked.

A context menu is a separate top-level popup over its owner. Native Win32 menus (class ``#32768``)
have no window owner at all: the owning window is only recorded in the owner thread's
GUITHREADINFO.hwndMenuOwner while the thread is in menu mode. The menu never becomes the
foreground window, so a click route that forces the hit window to the foreground first (the
driver's desktop-scope click) ends menu mode and the menu disappears before the click lands.
"""

import ctypes as c
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from apps.desktop.scripts import windwalker_native as native
from apps.desktop.scripts import windwalker_win32 as api

from tests.desktop.test_windwalker_native import OWNER, el, win
from tests.desktop.test_windwalker_visual_click import WinFake, owner

MENU, APP, DIALOG = 0x300, 0x100, 0x200


class FakeUser:
    """user32 surface _menu_owner reads: class name, window thread, GUI thread info, ancestors."""

    def __init__(self, cls="#32768", flags=0x14, menu_owner=APP, menu_tid=7, owner_tid=7):
        self.cls, self.flags, self.menu_owner = cls, flags, menu_owner
        self.tids = {MENU: menu_tid, APP: 7, DIALOG: 7}
        self.owner_tid = owner_tid

    def GetClassNameW(self, h, buf, n):
        buf.value = self.cls[:n - 1]  # truncates like the real call
        return len(buf.value)

    def GetWindowThreadProcessId(self, h, pid):
        return self.tids.get(int(h.value if hasattr(h, "value") else h), 0)

    def GetGUIThreadInfo(self, tid, info):
        if tid != self.owner_tid:
            return 0
        info = info._obj
        info.flags, info.rest[1] = self.flags, self.menu_owner
        return 1

    def GetAncestor(self, h, how):
        return int(h.value if hasattr(h, "value") else h)  # every fixture window is top-level


class NativeMenuOwner(unittest.TestCase):
    def test_unowned_native_menu_resolves_to_the_window_whose_thread_opened_it(self):
        self.assertEqual(api._menu_owner(FakeUser(), MENU), APP)
        self.assertEqual(api._menu_owner(FakeUser(menu_owner=DIALOG), MENU), DIALOG)

    def test_anything_else_keeps_its_own_identity(self):
        # Not a menu window, thread not in menu mode, or the menu belongs to another thread.
        for user in (FakeUser(cls="Chrome_WidgetWin_2"), FakeUser(flags=0), FakeUser(menu_tid=9),
                     FakeUser(menu_owner=0)):
            self.assertIsNone(api._menu_owner(user, MENU))


class ShellPopup(unittest.TestCase):
    """Explorer's desktop/XAML context menus: unowned captionless popups of the owner's thread."""

    def user(self, style, menu_tid=7):
        u = FakeUser(cls="Xaml_WindowedPopupClass", menu_tid=menu_tid)
        u.GetWindowLongW = lambda h, idx: style
        return u

    def test_owner_threads_captionless_popup_is_its_menu(self):
        self.assertTrue(api._thread_popup(self.user(0x80000000 | 0x10000000), MENU, APP))
        # A same-thread document window (caption) or another thread's popup never qualifies.
        self.assertFalse(api._thread_popup(self.user(0x80000000 | 0x00C00000), MENU, APP))
        self.assertFalse(api._thread_popup(self.user(0x80000000, menu_tid=9), MENU, APP))

    @mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
    def test_menu_key_popup_taking_foreground_is_not_a_focus_change(self):
        s = WinFake([win(10, 100, "Program Manager", "explorer.exe", 4), win(11, 100, "", "explorer.exe", 5)])
        s.expected = "10"
        s.focused = lambda: dict(window_id=11, pid=100)
        with mock.patch.object(type(s), "root_owner", staticmethod(lambda wid: None)), \
                mock.patch.object(api, "popup_of", create=True, side_effect=lambda w, o: (w, o) == (11, 10)):
            s.accept_active(11)
            s.expected = "12"
            with self.assertRaisesRegex(ValueError, "Focus changed"):
                s.accept_active(11)


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class MenuItemClick(unittest.TestCase):
    """Right-click (or the Menu key) -> observe -> click the item: the menu must survive to the click."""

    def setUp(self):
        self.apps = [win(10, 100, "Notes - Editor", z=5)]
        self.hit = owner(window_id=11, root_owner=10)  # the open menu covers the point
        self.sent = []
        patches = [
            mock.patch.object(native, "sys", SimpleNamespace(platform="win32")),
            mock.patch.object(api, "point_owner", side_effect=lambda x, y: dict(self.hit)),
            mock.patch.object(api, "window_geometry", side_effect=lambda wid: (100, (0, 0, 1000, 500))),
            mock.patch.object(api, "send_click", create=True,
                              side_effect=lambda *a, **k: self.sent.append(a[:5]) or True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def seeded(self, elements=()):
        s = WinFake(self.apps, list(elements))
        s.seed()
        return s

    def test_menu_item_click_goes_to_the_menu_without_activating_it(self):
        s = self.seeded()
        s.act({"action": "click", "x": 500, "y": 500, "target": "Copy"}, 0)
        self.assertFalse(s.points())  # never the driver's foreground-forcing click
        self.assertEqual(self.sent, [(10, 100, 500, 250, 1)])
        self.assertEqual(s.expected, "10")

    def test_owner_controls_under_the_menu_never_redirect_the_click(self):
        # The owner window's tree has its own "Copy" button below the menu; the item is chosen by point.
        copy = el(1, 100, 400, 80, 30)
        copy.role, copy.label = "Button", "Copy"
        s = self.seeded([copy])
        s._heard = "right click and choose copy"
        op = {"action": "click", "x": 500, "y": 500, "target": "Copy"}
        s.control_context(op)
        s.act(op, 0)
        self.assertEqual(self.sent, [(10, 100, 500, 250, 1)])

    def test_right_click_is_a_real_secondary_click_on_the_owner(self):
        self.hit = owner()
        s = self.seeded()
        s.runtime.ops.append("right_click")  # production rt.ops is windwalker.ops (asserted below)
        args, call = [], s.b.call_tool
        s.b.call_tool = lambda name, a, timeout=0: (args.append(a) if name == "click" else None) or call(name, a, timeout)
        s.act({"action": "right_click", "x": 500, "y": 500, "target": "Recycle Bin"}, 0)
        self.assertEqual([(pt[1], pt[2], pt[3]) for pt in s.points()], [(500, 250, 1)])
        self.assertEqual(args[-1]["button"], "right")
        self.assertFalse(self.sent)
        events = api.mouse_events(500, 250, 1, (0, 0, 1001, 501), "right")
        self.assertEqual([event[2] for event in events], [0xC001, 0x0008, 0x0010])

    def test_popup_absolute_move_round_trips_every_pixel_on_both_axes(self):
        for desk in [(0, 0, 1920, 1080), (-3840, -360, 5760, 2160), (0, -1080, 2560, 2520), (-32768, 0, 65536, 1080)]:
            left, top, width, height = desk
            for i in range(max(width, height)):
                x, y = i % width, i % height
                nx, ny, _ = api.mouse_events(left + x, top + y, 1, desk)[0]
                self.assertEqual((nx * width // 65536, ny * height // 65536), (x, y), desk)

    def test_schema_and_prompt_offer_right_click_not_a_substitute_key(self):
        from apps.desktop.scripts import windwalker

        self.assertIn("right_click", windwalker.ops)
        desktop = next(t for t in windwalker.session_spec()["tools"] if t["name"] == "desktop")
        self.assertIn("right_click", str(desktop["parameters"]))
        self.assertIn("never substitute another key such as shift+delete", desktop["description"])

    def test_plain_owner_click_keeps_the_driver_route(self):
        self.hit = owner()
        s = self.seeded()
        s.act({"action": "click", "x": 500, "y": 500}, 0)
        self.assertEqual(len(s.points()), 1)
        self.assertFalse(self.sent)


if __name__ == "__main__":
    unittest.main()

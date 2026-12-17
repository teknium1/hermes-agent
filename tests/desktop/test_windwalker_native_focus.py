"""Exact-window focus, verified tab activation and stop gates for the native backend (display-free)."""

import os
import unittest
from unittest import mock

from apps.desktop.scripts import windwalker_win32 as api
from tests.desktop.test_windwalker_native import OWNER, Fake, el, win


def tab_fake(selected=None, retitle=None):
    tab = el(8, 10, 10, 80, 25, wid=0, pid=0)
    tab.role, tab.label = "TabItem", "Travel"
    if selected is not None:
        tab.attributes = {"selected": selected}
    s = Fake([win(10, 100, "Work", "App", 1)], [tab])
    click = s.b.click

    def clicked(**k):
        r = click(**k)
        if retitle:
            s.wins[0]["title"] = retitle
        return r

    s.b.click = clicked
    return s, tab


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class ExactWindow(unittest.TestCase):
    def test_foreground_hwnd_missing_from_snapshot_is_not_its_sibling(self):
        s = Fake([win(10, 100, "Draft", "editor.exe", 4)])
        s.focused = lambda: dict(window_id=11, pid=100)
        with self.assertRaises(ValueError):
            s.current()
        with self.assertRaisesRegex(ValueError, "Focus unavailable"):
            s.activate_window(s.wins[0], 0)
        self.assertNotIn(("type", "draft text"), s.calls)

    def test_unverified_same_process_sibling_never_receives_typing(self):
        s = Fake([win(10, 100, "Draft", "editor.exe", 4), win(11, 100, "Other document", "editor.exe", 5)])
        s.focused = lambda: dict(window_id=11, pid=100)
        s.expected = "10"
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act(dict(action="type", text="draft text"), 0)
        self.assertFalse(any(c[0] == "type" for c in s.calls))

    def test_verified_owned_dialog_still_accepted(self):
        s = Fake([win(10, 100, "Draft", "editor.exe", 4), win(11, 100, "Save As", "editor.exe", 5)])
        s.focused = lambda: dict(window_id=11, pid=100)
        s.expected = "10"
        with mock.patch.object(type(s), "root_owner", staticmethod(lambda wid: 10)):
            s.accept_active(11)
        with mock.patch.object(type(s), "root_owner", staticmethod(lambda wid: 12)), \
                self.assertRaises(ValueError):
            s.accept_active(11)

    def test_pid_only_focus_keeps_same_app_sheets(self):
        # macOS reports only the front pid; a same-app sheet remains acceptable there.
        s = Fake([win(10, 100, "Draft", z=4), win(11, 100, "Save", z=5)])
        s.focused = lambda: dict(pid=100)
        s.expected = "10"
        s.accept_active(11)
        self.assertEqual(s.current(), (11, 100))

    def test_exact_handle_must_also_match_pid(self):
        s = Fake([win(10, 200, "Draft", z=4)])
        s.focused = lambda: dict(window_id=10, pid=100)
        with self.assertRaises(ValueError):
            s.current()


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class VerifiedTab(unittest.TestCase):
    def test_click_without_selection_or_title_evidence_refuses_then_no_input(self):
        s, _ = tab_fake(selected=False)
        with self.assertRaisesRegex(ValueError, "Focus unavailable"):
            s.focus_tab(s.wins, "travel", 0)
        self.assertEqual(sum(c[0] == "click" for c in s.calls), 1)  # never retried

    def test_window_title_evidence_accepts(self):
        s, _ = tab_fake(retitle="Travel - App")
        self.assertEqual(s.focus_tab(s.wins, "travel", 0), 10)

    def test_selected_attribute_evidence_accepts(self):
        s, tab = tab_fake(selected=False)
        click = s.b.click
        s.b.click = lambda **k: (tab.attributes.update(selected=True), click(**k))[1]
        self.assertEqual(s.focus_tab(s.wins, "travel", 0), 10)


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class StopGates(unittest.TestCase):
    def test_stop_during_final_focus_check_does_not_click_tab(self):
        s, _ = tab_fake(retitle="Travel - App")

        def focused():
            if sum(c[0] == "capture" for c in s.calls) == 2:
                s.stop.set()
            return dict(pid=100, window_id=10)

        s.focused = focused
        with self.assertRaisesRegex(ValueError, "Stopped"):
            s.focus_tab(s.wins, "travel", 0)
        self.assertFalse(any(c[0] == "click" for c in s.calls))

    def test_stop_during_restore_lookup_does_not_launch(self):
        s, launches = Fake([]), []
        with mock.patch.object(api, "installed_apps", lambda: [api.InstalledApp("Notes", "NotesApp", "")]), \
                mock.patch.object(api, "restore_app", lambda app, guard: s.stop.set() or False), \
                mock.patch.object(api, "launch", launches.append), \
                self.assertRaisesRegex(ValueError, "Stopped"):
            s.open_app(dict(action="open_app", text="Notes"), 0)
        self.assertEqual(launches, [])

    def test_stop_after_restore_does_not_activate(self):
        s = Fake([])
        restored = []
        with mock.patch.object(api, "installed_apps", lambda: [api.InstalledApp("Notes", "NotesApp", "")]), \
                mock.patch.object(api, "restore_app", lambda app, guard: restored.append(1) or s.stop.set() or True), \
                mock.patch.object(api, "launch", lambda app: self.fail("launched")), \
                self.assertRaisesRegex(ValueError, "Stopped"):
            s.open_app(dict(action="open_app", text="Notes"), 0)
        self.assertEqual(restored, [1])


if __name__ == "__main__":
    unittest.main()

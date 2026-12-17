"""Stop / focus / identity races during the UI Automation lookup that precedes a tab selection.

``UiaReader._find`` can walk thousands of nodes after ``ready()``/``mark()``; anything that changes
meanwhile (Stop, a new epoch, the foreground window, the element behind the runtime id) must refuse
the COM action itself. Assertions count actual SelectionItem.Select / DoDefaultAction calls.
"""

import ctypes
import os
import threading
import unittest
from unittest import mock

from apps.desktop.scripts import windwalker_tabs as tabs
from tests.desktop import test_windwalker_tabs as fixtures
from tests.desktop.test_windwalker_tabs import OWNER, tab

SELECT, LEGACY = object(), object()


class Desk:
    """Stand-in for the worker session: Stop event, epoch and the foreground window."""

    def __init__(self):
        self.stop, self.epoch, self.front, self.events = threading.Event(), 0, (10, 100), []

    def guard(self):
        self.events.append("guard")
        if self.stop.is_set() or self.epoch != 0:
            raise ValueError("Stopped")

    def mark(self):
        self.guard()
        self.events.append("mark")

    def ready(self, t):
        self.events.append("ready")
        if self.front != (t.hwnd, t.pid):
            raise ValueError("Target changed")


def uia(found, *, during_find=None, element=None, pattern=SELECT, after_pattern=None):
    """A UiaReader whose COM layer is faked; ``element`` overrides what the found node reports."""
    u = object.__new__(tabs.UiaReader)
    u.c = ctypes
    u.guid = lambda _: 1
    u._physical = lambda fn: fn()
    u.release = mock.Mock()
    u.tabs = mock.Mock(side_effect=lambda *a, **kw: [t for t in found()])
    target = found()[-1]
    seen = {**dict(key=target.key, name=target.name, pid=target.pid, enabled=True), **(element or {})}

    def find(_t):
        if during_find:
            during_find()
        return 77

    u._find = find
    u.runtime_id = lambda el: seen["key"]
    u.name = lambda el: seen["name"]
    u.int_prop = lambda el, slot: int(seen["enabled"]) if slot == tabs._EL_ENABLED else tabs._CT_TABITEM
    u.variant = lambda el, prop: seen["pid"] if prop == tabs._PROP_PROCESS_ID else None

    def out_ptr(ptr, slot, kind=None, *a, **kw):
        if slot != tabs._EL_PATTERN_AS:
            return 0
        if after_pattern:
            after_pattern()
        wanted = {tabs._PAT_SELECTIONITEM: SELECT, tabs._PAT_LEGACY: LEGACY}[kind]
        return 501 if wanted is pattern else 0

    u.out_ptr = out_ptr
    u.call = mock.Mock()
    return u


def strip(selected=False):
    return [tab("Work", selected=not selected), tab("Inbox", selected=selected)]


class GateBeforeComAction(unittest.TestCase):
    def run_select(self, reader, desk, **kw):
        return tabs.select_tab("inbox", [dict(window_id=10, pid=100)], reader, guard=desk.guard,
                               mark=desk.mark, ready=desk.ready, activate=lambda row: row["window_id"],
                               timeout=0.05, **kw)

    def actions(self, reader):
        return [c for c in reader.call.call_args_list if c.args[1] in (tabs._SEL_SELECT, tabs._LEGACY_DEFAULT_ACTION)]

    def test_stop_during_lookup_sends_no_select(self):
        desk = Desk()
        reader = uia(strip, during_find=desk.stop.set)
        with self.assertRaisesRegex(ValueError, "^Stopped$"):
            self.run_select(reader, desk)
        self.assertEqual(self.actions(reader), [])
        self.assertNotIn("mark", desk.events)

    def test_stop_during_lookup_sends_no_legacy_default_action(self):
        desk = Desk()
        reader = uia(strip, during_find=desk.stop.set, pattern=LEGACY)
        with self.assertRaisesRegex(ValueError, "^Stopped$"):
            self.run_select(reader, desk)
        self.assertEqual(self.actions(reader), [])

    def test_stop_while_fetching_the_pattern_sends_nothing(self):
        desk = Desk()
        reader = uia(strip, after_pattern=desk.stop.set)
        with self.assertRaisesRegex(ValueError, "^Stopped$"):
            self.run_select(reader, desk)
        self.assertEqual(self.actions(reader), [])

    def test_new_epoch_during_lookup_sends_nothing(self):
        desk = Desk()
        reader = uia(strip, during_find=lambda: setattr(desk, "epoch", 1))
        with self.assertRaisesRegex(ValueError, "^Stopped$"):
            self.run_select(reader, desk)
        self.assertEqual(self.actions(reader), [])

    def test_focus_lost_during_lookup_sends_nothing(self):
        desk = Desk()
        reader = uia(strip, during_find=lambda: setattr(desk, "front", (11, 100)))
        with self.assertRaisesRegex(ValueError, "^Target changed$"):
            self.run_select(reader, desk)
        self.assertEqual(self.actions(reader), [])
        self.assertNotIn("mark", desk.events)

    def test_recycled_element_identity_sends_nothing(self):
        for change in (dict(name="Docs"), dict(key="other"), dict(pid=999), dict(enabled=False)):
            with self.subTest(change=change):
                desk = Desk()
                reader = uia(strip, element=change)
                with self.assertRaisesRegex(ValueError, "^Target changed$"):
                    self.run_select(reader, desk)
                self.assertEqual(self.actions(reader), [])
                self.assertNotIn("mark", desk.events)

    def already(self, change):
        """First read resolves Inbox, the fresh read finds it selected; ``change`` lands meanwhile."""
        desk = Desk()
        reader = uia(strip)
        reads = iter([strip(), strip(selected=True)])

        def read(*a, **kw):
            out = next(reads)
            if reader.tabs.call_count == 2:
                change(desk)
            return out

        reader.tabs = mock.Mock(side_effect=read)
        return desk, reader

    def test_stop_before_already_selected_result_is_not_success(self):
        desk, reader = self.already(lambda d: d.stop.set())
        with self.assertRaisesRegex(ValueError, "^Stopped$"):
            self.run_select(reader, desk)
        self.assertEqual(self.actions(reader), [])

    def test_focus_lost_before_already_selected_result_is_not_success(self):
        desk, reader = self.already(lambda d: setattr(d, "front", (11, 100)))
        with self.assertRaisesRegex(ValueError, "^Target changed$"):
            self.run_select(reader, desk)

    def test_control_already_selected_still_succeeds_without_input(self):
        desk, reader = self.already(lambda d: None)
        result = self.run_select(reader, desk)
        self.assertEqual((result.method, result.verified), ("already", True))
        self.assertEqual(self.actions(reader), [])
        self.assertNotIn("mark", desk.events)

    def test_control_unchanged_state_selects_exactly_once_after_the_final_gate(self):
        for pattern in (SELECT, LEGACY):
            with self.subTest(pattern=pattern):
                desk = Desk()
                reads = [strip(), strip(), strip(selected=True)]
                reader = uia(strip, pattern=pattern)
                reader.tabs = mock.Mock(side_effect=reads)
                order = []
                reader.call.side_effect = lambda *a, **kw: order.append(list(desk.events))
                result = self.run_select(reader, desk)
                self.assertEqual((result.method, result.verified), ("select", True))
                self.assertEqual(len(self.actions(reader)), 1)
                self.assertEqual(order[0][-4:], ["guard", "ready", "guard", "mark"])  # gate right before COM
                self.assertEqual(desk.events.count("mark"), 1)

    def test_no_pattern_falls_back_to_click_behind_the_same_gate(self):
        desk = Desk()
        reader = uia(strip, pattern=None)
        reader.tabs = mock.Mock(side_effect=[strip(), strip(), strip(selected=True)])
        clicks = []
        result = self.run_select(reader, desk, click=lambda x, y: clicks.append((list(desk.events), x, y)))
        self.assertEqual(result.method, "click")
        self.assertEqual(len(clicks), 1)
        self.assertEqual(clicks[0][0][-4:], ["guard", "ready", "guard", "mark"])
        self.assertEqual(desk.events.count("mark"), 1)


class NativeWiring(unittest.TestCase):
    """Real worker guard/epoch/frontmost checks (display-free fixture), UIA COM layer faked."""

    def setUp(self):
        f = fixtures.VisualTabClick()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f = f
        p = mock.patch.dict(os.environ, HUD_OWNER_PID=OWNER)
        p.start()
        self.addCleanup(p.stop)

    def test_stop_during_lookup_in_the_worker_sends_nothing(self):
        holder = {}
        reader = uia(lambda: [tab("Docs", selected=True), tab("Inbox")],
                     during_find=lambda: holder["s"].stop.set())
        s = holder["s"] = self.f.seeded([], reader=reader)
        with self.assertRaisesRegex(ValueError, "Stopped"):
            s.act({"action": "focus", "text": "Inbox"}, 0)
        self.assertEqual([c for c in reader.call.call_args_list if c.args[1] == tabs._SEL_SELECT], [])
        self.assertFalse(s.points())


if __name__ == "__main__":
    unittest.main(verbosity=2)

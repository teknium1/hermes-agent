"""Semantic tab selection (display-free): strip vs document tabs, ambiguity, close buttons, verified state."""

import os
import sys
import unittest
from unittest import mock

from apps.desktop.scripts import windwalker_tabs as tabs
from apps.desktop.scripts.windwalker_tabs import Tab, TabError
from tests.desktop.test_windwalker_native import OWNER, Fake, el, win


def tab(name, *, key=None, strip="strip", doc=False, selected=False, hwnd=10, pid=100,
        rect=(0, 0, 200, 30), blockers=()):
    return Tab(name=name, key=key or f"{strip}/{name}", strip=strip, in_document=doc, selected=selected,
               hwnd=hwnd, pid=pid, rect=rect, blockers=tuple(blockers))


class Reader:
    """Fake UIA reader: ``tree`` maps hwnd -> (strip tabs, document tabs); select flips state."""

    def __init__(self, tree, select_ok=True, flip=True):
        self.tree, self.select_ok, self.flip, self.calls = tree, select_ok, flip, []

    def tabs(self, hwnd, pid, documents=False):
        self.calls.append(("tabs", hwnd, documents))
        strip, docs = self.tree.get(hwnd, ([], []))
        return list(docs if documents else strip)

    def select(self, t):
        self.calls.append(("select", t.key))
        if self.select_ok and self.flip:
            for group in self.tree[t.hwnd]:
                for i, other in enumerate(group):
                    if other.strip == t.strip:
                        group[i] = other._replace(selected=other.key == t.key)
        return self.select_ok


class Resolve(unittest.TestCase):
    def test_strip_tab_beats_same_named_document_tab(self):
        strip, page = tab("Travel"), tab("Travel", strip="page", doc=True)
        self.assertEqual(tabs.resolve([page, strip], "travel"), strip)
        self.assertEqual(tabs.resolve([page, strip], "travel", scope="document"), page)

    def test_exact_beats_prefix_and_prefix_beats_word(self):
        exact, prefix, word = tab("Travel"), tab("Travel - Booking"), tab("My Travel plans")
        self.assertEqual(tabs.resolve([word, prefix, exact], "Travel"), exact)
        self.assertEqual(tabs.resolve([word, prefix], "travel"), prefix)
        self.assertEqual(tabs.resolve([word], "travel"), word)

    def test_status_suffix_is_not_part_of_the_title(self):
        t = tab("Travel - Memory usage - 24.5 MB")
        self.assertEqual(tabs.resolve([t, tab("Travel plans")], "travel"), t)

    def test_same_tier_duplicates_are_ambiguous_never_first(self):
        with self.assertRaises(TabError) as ctx:
            tabs.resolve([tab("Inbox", key="a"), tab("Inbox", key="b", hwnd=11)], "inbox")
        self.assertEqual(str(ctx.exception), "Ambiguous window")
        self.assertEqual(ctx.exception.code, "ambiguous_tab")

    def test_fragments_and_short_words_do_not_match(self):
        with self.assertRaisesRegex(TabError, "No window"):
            tabs.resolve([tab("Travel")], "tra")
        with self.assertRaisesRegex(TabError, "No window"):
            tabs.resolve([tab("Travelogue")], "travel")

    def test_disabled_tabs_are_not_targets(self):
        with self.assertRaisesRegex(TabError, "No window"):
            tabs.resolve([tab("Travel")._replace(enabled=False)], "travel")


class SafePoint(unittest.TestCase):
    def test_point_avoids_close_and_mute_buttons(self):
        t = tab("Travel", rect=(100, 0, 300, 30), blockers=[(270, 5, 290, 25), (250, 5, 268, 25)])
        x, y = tabs.safe_point(t)
        self.assertTrue(100 <= x < 250 and 0 <= y < 30)
        for left, top, right, bottom in t.blockers:
            self.assertFalse(left - 4 <= x <= right + 4 and top <= y <= bottom)

    def test_fully_covered_or_empty_tab_has_no_point(self):
        self.assertIsNone(tabs.safe_point(tab("x", rect=(0, 0, 20, 20), blockers=[(0, 0, 20, 20)])))
        self.assertIsNone(tabs.safe_point(tab("x", rect=(0, 0, 0, 0))))


class SelectTab(unittest.TestCase):
    def run_select(self, reader, title="travel", windows=None, **kw):
        windows = windows or [dict(window_id=10, pid=100, title="Work")]
        events = []
        kw.setdefault("activate", lambda row: events.append(("activate", row["window_id"])) or row["window_id"])
        result = tabs.select_tab(title, windows, reader, guard=lambda: events.append("guard"),
                                 mark=lambda: events.append("mark"), timeout=0.2, **kw)
        return result, events

    def test_selects_strip_tab_through_pattern_and_verifies_state(self):
        strip = [tab("Work", selected=True), tab("Travel")]
        page = [tab("Travel", strip="page", doc=True)]
        reader = Reader({10: (strip, page)})
        result, events = self.run_select(reader, click=lambda *_: self.fail("clicked"))
        self.assertEqual((result.hwnd, result.name, result.method, result.verified), (10, "Travel", "select", True))
        self.assertEqual([c for c in reader.calls if c[0] == "select"], [("select", "strip/Travel")])
        self.assertLess(events.index("mark"), len(events))

    def test_document_tabs_are_read_only_when_no_strip_tab_matches(self):
        reader = Reader({10: ([tab("Work", selected=True)], [tab("Billing", strip="page", doc=True)])})
        result, _ = self.run_select(reader, title="billing")
        self.assertTrue(result.in_document)
        self.assertIn(("tabs", 10, True), reader.calls)
        reader = Reader({10: ([tab("Travel")], [tab("Travel", strip="page", doc=True)])})
        self.run_select(reader)
        self.assertNotIn(("tabs", 10, True), reader.calls)  # strip hit: page content never walked

    def test_alert_suffix_must_not_change_duplicate_order_or_identity(self):
        for suffix in ("Audio playing", "Network error", "Crashed", "Camera or microphone recording",
                       "Audio muted", "Camera and microphone recording", "Microphone recording",
                       "Camera recording", "Tab content shared", "Desktop content shared",
                       "Video playing in picture-in-picture mode", "Permission requested, press F6 to respond",
                       "Audio playing - Memory usage - 32 MB", "Pinned", "High memory usage - 900 MB",
                       "Inactive tab - 175 MB freed up", "Pinned - Audio playing - High memory usage - 1.5 GB"):
            with self.subTest(suffix=suffix):
                strip = [tab("Bills" + extra, key=str(i), rect=(100*i, 0, 100*i+90, 30))
                         for i, extra in enumerate((" - " + suffix, "", ""))]
                with self.assertRaises(TabError):
                    tabs.resolve(strip, "Bills")
                self.assertEqual(tabs.resolve(strip, "Bills", ordinal=2).key, "1")
                self.assertEqual(len(tabs.twins(strip, strip[0])), 3)

    def test_explicit_group_must_not_fall_back_to_the_wrong_inbox(self):
        home = tab("Inbox - Part of group Home")
        work = tab("Inbox - Part of group Work - Pinned - Audio playing")
        request = tabs.tab_request("Inbox - Part of group Work tab")
        assert request is not None
        title, ordinal = request
        with self.assertRaises(TabError):
            tabs.resolve([home], title, ordinal)
        self.assertEqual(tabs.resolve([home, work], title, ordinal), work)
        self.assertEqual(len(tabs.twins([home, work], work)), 2)
        self.assertEqual(tabs.match([home], work, [work]), [])

    def test_group_filters_before_ranking_titles_with_site_suffixes(self):
        request = tabs.tab_request("Go to the Budget tab in the Work group")
        assert request is not None
        other = [tab("Budget - Part of group Workspace"), tab("Budget - Part of group Home"), tab("Budget")]
        sheet = tab("Budget - Google Sheets - Part of group Work - Audio muted")
        exact = tab("Budget - Part of group Work")
        self.assertEqual(tabs.resolve([*other, sheet], *request), sheet)
        self.assertEqual(tabs.resolve([sheet, exact], *request), exact)
        with self.assertRaises(TabError):
            tabs.resolve(other, *request)
        with self.assertRaises(TabError):
            tabs.resolve([sheet, tab("Budget - Excel - Part of group Work")], *request)

    def test_already_selected_tab_is_not_reselected(self):
        reader = Reader({10: ([tab("Travel", selected=True)], [])})
        result, events = self.run_select(reader)
        self.assertEqual(result.method, "already")
        self.assertFalse(any(c[0] == "select" for c in reader.calls))
        self.assertIn(("activate", 10), events)

    def test_unchanged_state_fails_once_never_retries(self):
        reader = Reader({10: ([tab("Work", selected=True), tab("Travel")], [])}, flip=False)
        with self.assertRaises(TabError) as ctx:
            self.run_select(reader)
        self.assertEqual((str(ctx.exception), ctx.exception.code), ("Focus unavailable", "not_selected"))
        self.assertEqual(sum(c[0] == "select" for c in reader.calls), 1)

    def test_sibling_still_selected_is_not_success(self):
        strip = [tab("Work", selected=True), tab("Travel")]
        reader = Reader({10: (strip, [])}, flip=False)
        reader.select = lambda t: strip.__setitem__(1, strip[1]._replace(selected=True)) or True
        with self.assertRaisesRegex(TabError, "Focus unavailable"):
            self.run_select(reader)

    def test_unknown_state_uses_window_title_transition_as_evidence(self):
        # Old contract: any title naming the tab was evidence, even one unchanged by the input.
        strip = [tab("Work", selected=None), tab("Travel", selected=None)]
        reader = Reader({10: (strip, [])}, flip=False)
        title = ["Work - App"]
        reader.select = lambda t: title.__setitem__(0, "Travel - App") or True
        result, _ = self.run_select(reader, title_says=tabs.WindowTitles(lambda hwnd: title[0]))
        self.assertEqual((result.method, result.verified), ("select", True))
        with self.assertRaisesRegex(TabError, "Focus unavailable"):
            self.run_select(Reader({10: ([tab("Travel", selected=None)], [])}, flip=False),
                            title_says=lambda hwnd, name: False)

    def test_unchanged_or_neighbour_title_is_not_evidence(self):
        for title, names in (("My Travel plans", ("Work", "Travel")),          # loose, unchanged
                             ("Travel Maps - App", ("Travel Maps", "Travel"))):  # a neighbour's title
            with self.subTest(title=title):
                reader = Reader({10: ([tab(n, selected=None) for n in names], [])}, flip=False)
                with self.assertRaises(TabError) as ctx:
                    self.run_select(reader, title_says=tabs.WindowTitles(lambda hwnd: title))
                self.assertEqual(ctx.exception.code, "not_selected")
                self.assertEqual(sum(c[0] == "select" for c in reader.calls), 1)  # one input, no retry

    def test_title_that_is_the_unique_tab_needs_no_input(self):
        reader = Reader({10: ([tab("Work", selected=None), tab("Travel", selected=None)], [])})
        result, events = self.run_select(reader, title_says=tabs.WindowTitles(lambda hwnd: "Travel - App"))
        self.assertEqual(result.method, "already")
        self.assertFalse(any(c[0] == "select" for c in reader.calls))
        self.assertNotIn("mark", events)

    def test_duplicate_title_without_state_or_title_change_is_not_confirmed(self):
        strip = [tab("Inbox", key="a", selected=None, rect=(0, 0, 100, 30)),
                 tab("Inbox", key="b", selected=None, rect=(100, 0, 200, 30))]
        reader = Reader({10: (strip, [])}, flip=False)
        with self.assertRaises(TabError) as ctx:
            self.run_select(reader, title="inbox", ordinal=2, title_says=tabs.WindowTitles(lambda hwnd: "Inbox - App"))
        self.assertEqual(ctx.exception.code, "not_selected")
        self.assertEqual([c for c in reader.calls if c[0] == "select"], [("select", "b")])

    def test_positively_selected_sibling_contradicts_unknown_target(self):
        strip = [tab("Inbox", key="a", selected=True, rect=(0, 0, 100, 30)),
                 tab("Inbox", key="b", selected=None, rect=(100, 0, 200, 30))]
        self.assertFalse(tabs.state(strip, strip[1], strip))
        self.assertIsNone(tabs.state([strip[0]._replace(selected=None), strip[1]], strip[1], strip))

    def test_identity_is_title_and_position_never_a_recycled_key(self):
        inbox, docs = tab("Inbox", key="som/1"), tab("Docs", key="som/3", rect=(200, 0, 400, 30))
        # Inbox closed and Docs now reports index 1: the key is reused by another tab.
        self.assertEqual(tabs.match([tab("Docs", key="som/1"), tab("Other", key="som/3")], inbox, [inbox, docs]), [])
        # Unique title whose key shifted: still that tab (title is its identity).
        moved = tab("Inbox", key="som/5")
        self.assertEqual(tabs.match([docs, moved], inbox, [inbox, docs]), [moved])
        # Duplicates: second Inbox closed, first remains -> ordinal vanished; a new twin -> ambiguous.
        left, right = tab("Inbox", key="L"), tab("Inbox", key="R", rect=(200, 0, 400, 30))
        self.assertEqual(tabs.match([left], right, [left, right]), [])
        self.assertEqual(len(tabs.match([left, right, tab("Inbox", key="N", rect=(400, 0, 600, 30))],
                                        right, [left, right])), 3)
        # Same count but the key at that position changed: recycled, refuse.
        self.assertEqual(tabs.match([left, tab("Inbox", key="X", rect=(200, 0, 400, 30))], right, [left, right]), [])
        self.assertEqual(tabs.match([left, right], right, [left, right]), [right])

    def test_closed_ordinal_target_refuses_before_input(self):
        left = tab("Inbox", key="L", selected=True, rect=(0, 0, 100, 30))
        right = tab("Inbox", key="R", rect=(100, 0, 200, 30))
        reader = Reader({10: ([left, right], [])})

        def activate(row):
            reader.tree[10] = ([left], [])  # the second Inbox closed meanwhile
            return 10

        with self.assertRaises(TabError) as ctx:
            self.run_select(reader, title="inbox", ordinal=2, activate=activate)
        self.assertEqual(ctx.exception.code, "target_changed")
        self.assertFalse(any(c[0] == "select" for c in reader.calls))

    def test_pattern_unavailable_clicks_clear_of_close_button(self):
        strip = [tab("Work", selected=True), tab("Travel", rect=(200, 0, 400, 30), blockers=[(370, 5, 390, 25)])]
        reader = Reader({10: (strip, [])}, select_ok=False)
        clicks = []

        def click(x, y):
            clicks.append((x, y))
            strip[:] = [strip[0]._replace(selected=False), strip[1]._replace(selected=True)]

        result, _ = self.run_select(reader, click=click)
        self.assertEqual(result.method, "click")
        ((x, y),) = clicks
        self.assertTrue(200 <= x < 366 and 0 <= y < 30)

    def test_pattern_unavailable_without_click_route_refuses(self):
        reader = Reader({10: ([tab("Travel")], [])}, select_ok=False)
        with self.assertRaisesRegex(TabError, "Focus unavailable"):
            self.run_select(reader)

    def test_target_vanishing_after_activation_refuses_before_input(self):
        reader = Reader({10: ([tab("Travel")], [])})

        def activate(row):
            reader.tree[10] = ([tab("Work", selected=True)], [])  # the tab closed meanwhile
            return 10

        with self.assertRaises(TabError) as ctx:
            self.run_select(reader, activate=activate)
        self.assertEqual(str(ctx.exception), "Target changed")
        self.assertFalse(any(c[0] == "select" for c in reader.calls))

    def test_stop_before_input_never_selects(self):
        reader = Reader({10: ([tab("Travel")], [])})

        def mark():
            raise ValueError("Stopped")

        with self.assertRaisesRegex(ValueError, "Stopped"):
            tabs.select_tab("travel", [dict(window_id=10, pid=100)], reader, guard=lambda: None, mark=mark,
                            activate=lambda row: 10, timeout=0.1)
        self.assertFalse(any(c[0] == "select" for c in reader.calls))

    def test_cross_window_duplicates_are_ambiguous(self):
        reader = Reader({10: ([tab("Travel", hwnd=10)], []), 11: ([tab("Travel", hwnd=11, key="b")], [])})
        with self.assertRaisesRegex(TabError, "Ambiguous window"):
            self.run_select(reader, windows=[dict(window_id=10, pid=100), dict(window_id=11, pid=100)])
        self.assertFalse(any(c[0] == "select" for c in reader.calls))


class Platform(unittest.TestCase):
    def test_uia_reader_is_absent_off_windows(self):
        if sys.platform != "win32":
            self.assertIsNone(tabs.uia_reader())


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class NativeIntegration(unittest.TestCase):
    def native(self, reader, elements=()):
        s = Fake([win(10, 100, "Work", "App", 1)], list(elements))
        s.tab_reader = lambda: reader
        return s

    def test_focus_picks_strip_tab_when_page_has_same_named_tab(self):
        # Driver SOM sees two indistinguishable "Travel" TabItems (strip + page content).
        a, b = el(8, 10, 10, 80, 25, wid=0, pid=0), el(9, 10, 300, 80, 25, wid=0, pid=0)
        a.role = b.role = "TabItem"
        a.label = b.label = "Travel"
        reader = Reader({10: ([tab("Work", selected=True), tab("Travel")], [tab("Travel", strip="p", doc=True)])})
        s = self.native(reader, [a, b])
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(s.focus(dict(action="focus", text="Travel"), 0), 10)
        self.assertEqual([c for c in reader.calls if c[0] == "select"], [("select", "strip/Travel")])
        self.assertFalse(any(c[0] == "click" for c in s.calls))

    def test_active_title_does_not_shield_an_exact_inactive_tab(self):
        reader = Reader({10: ([tab("Inbox Archive", selected=True), tab("Inbox")], [])})
        s = Fake([win(10, 100, "Inbox Archive - Browser", "App", 1)])
        s.tab_reader = lambda: reader
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(s.focus(dict(action="focus", text="Inbox"), 0), 10)
        self.assertEqual([c for c in reader.calls if c[0] == "select"], [("select", "strip/Inbox")])

    def test_window_title_match_without_an_exact_tab_skips_selection(self):
        for title, tree in (("Inbox Archive - Browser", [tab("Inbox Archive", selected=True), tab("Docs")]),
                            ("Inbox - Browser", [tab("Inbox", selected=True), tab("Docs")])):
            with self.subTest(title=title):
                reader = Reader({10: (tree, [])})
                s = Fake([win(10, 100, title, "App", 1)])
                s.tab_reader = lambda: reader
                with mock.patch.object(sys, "platform", "win32"):
                    self.assertEqual(s.focus(dict(action="focus", text="Inbox"), 0), 10)
                self.assertFalse([c for c in reader.calls if c[0] == "select"])
                if title.startswith("Inbox -"):
                    self.assertEqual(reader.calls, [])  # the title already names the active tab: no read

    def test_select_tab_api_by_title(self):
        reader = Reader({10: ([tab("Work", selected=True), tab("Travel")], [])})
        s = self.native(reader)
        with mock.patch.object(sys, "platform", "win32"):
            result = s.select_tab("Travel", 0)
        self.assertEqual((result.hwnd, result.verified), (10, True))

    def test_select_tab_accepts_hermes_but_skips_protected_windows(self):
        reader = Reader({10: ([tab("Travel")], [])})
        s = Fake([win(10, int(OWNER), "Hermes", "Hermes", 1)])
        self.assertEqual(s.tab_windows(s.visible()), s.wins)
        s = Fake([win(10, 300, "Password", "1Password", 1)])
        s.tab_reader = lambda: reader
        with mock.patch.object(sys, "platform", "win32"), self.assertRaisesRegex(ValueError, "No window"):
            s.select_tab("Travel", 0)
        self.assertEqual(reader.calls, [])

    def test_no_reader_keeps_driver_tree_route(self):
        t = el(8, 10, 10, 80, 25, wid=0, pid=0)
        t.role, t.label = "TabItem", "Travel"
        s = self.native(None, [t])
        click = s.b.click
        s.b.click = lambda **k: (s.wins[0].update(title="Travel - App"), click(**k))[1]
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(s.focus(dict(action="focus", text="Travel"), 0), 10)
        self.assertIn(("click", 8, 1, "foreground"), s.calls)


def strip_elements(*names, y=0, h=14, width=80, start=120):
    """A browser-like strip: each TabItem with a child Close button at its right edge."""
    out, x = [], start
    for i, name in enumerate(names):
        item = el(2 * i + 1, x, y, width, h, wid=0, pid=0)
        item.role, item.label = "TabItem", name
        close = el(2 * i + 2, x + width - 18, y + 2, 14, h - 4, wid=0, pid=0)
        close.role, close.label = "Button", "Close"
        out += [item, close]
        x += width
    return out


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class VisualTabClick(unittest.TestCase):
    """The real trace: target 'Twitter tab' at x390 y14 lands on a neighbour; then x235."""

    def setUp(self):
        from apps.desktop.scripts import windwalker_native as native
        from apps.desktop.scripts import windwalker_win32 as api
        from tests.desktop.test_windwalker_visual_click import RECT, owner

        self.apps = [win(10, 100, "Google - Browser", z=5)]
        for p in (mock.patch.object(native, "sys", mock.Mock(platform="win32")),
                  mock.patch.object(api, "point_owner", side_effect=lambda x, y: owner()),
                  mock.patch.object(api, "window_geometry", side_effect=lambda wid: (100, RECT))):
            p.start()
            self.addCleanup(p.stop)

    def seeded(self, elements, retitle=None, reader=None):
        from tests.desktop.test_windwalker_visual_click import WinFake

        s = WinFake(self.apps, elements)
        s.tab_reader = lambda: reader
        s.seed()
        if retitle:
            tool = s.b.call_tool

            def call_tool(name, args, timeout=0):
                out = tool(name, args, timeout)
                if name == "click":
                    s.wins[0]["title"] = retitle
                return out

            s.b.call_tool = call_tool
        return s

    @staticmethod
    def click(target, x=390, y=14):
        return {"action": "click", "x": x, "y": y, "target": target}

    def test_named_tab_is_clicked_by_name_not_by_the_neighbouring_point(self):
        # Tabs: Docs 120-200, Twitter 200-280 (close 262-276), Google 280-360, Mail 360-440.
        s = self.seeded(strip_elements("Docs", "Twitter", "Google", "Mail"), retitle="Twitter - Browser")
        s.act(self.click("Twitter tab"), 0)
        (point,) = s.points()
        self.assertTrue(200 <= point[1] < 258, point)  # inside Twitter, left of its Close button
        self.assertEqual(point[2], 7)
        self.assertFalse([c for c in s.calls if c[0] == "click"])  # one route only

    def test_duplicate_names_refuse_with_an_ordinal_resolution(self):
        s = self.seeded(strip_elements("Twitter", "Mail", "Twitter"))
        with self.assertRaisesRegex(ValueError, "^Ambiguous tab$"):
            s.act(self.click("Twitter tab"), 0)
        self.assertFalse(s.points())
        s = self.seeded(strip_elements("Twitter", "Mail", "Twitter"), retitle="Twitter - Browser")
        # A changed title confirms the name, not which duplicate received the click.
        with self.assertRaisesRegex(ValueError, "^Tab not confirmed$"):
            s.act(self.click("second Twitter tab"), 0)
        (point,) = s.points()
        self.assertTrue(280 <= point[1] < 360, point)

    def test_only_positive_strip_selection_can_keep_the_current_page_plan(self):
        for selected in (True, False):
            with self.subTest(selected=selected):
                reader = Reader({10: ([tab("Travel", selected=selected)], [])})
                s = self.seeded([], reader=reader)
                result = s.act(self.click("Travel tab"), 0)
                self.assertEqual(isinstance(result, tabs.UnchangedTabWindow), selected)

    def test_unknown_name_never_clicks_the_tab_under_the_point(self):
        s = self.seeded(strip_elements("Docs", "Twitter", "Google", "Mail"))
        with self.assertRaisesRegex(ValueError, "^Tab not found$"):
            s.act(self.click("Reddit tab"), 0)
        self.assertFalse(s.points())

    def test_click_without_selection_evidence_is_reported_once_not_retried(self):
        s = self.seeded(strip_elements("Docs", "Twitter", "Google"))
        with self.assertRaisesRegex(ValueError, "^Tab not confirmed$"):
            s.act(self.click("Twitter tab"), 0)
        self.assertEqual(len(s.points()), 1)

    def test_no_op_click_on_a_duplicate_or_neighbour_title_is_not_confirmed(self):
        cases = [("Google - Browser", ("Google", "Google"), "second Google tab", None),
                 ("Google - Browser", ("Google", "Google"), "second Google tab", True),  # first positively selected
                 ("Google Maps - Browser", ("Google Maps", "Google"), "Google tab", None)]
        for title, names, target, first_selected in cases:
            with self.subTest(title=title, target=target, first_selected=first_selected):
                self.apps[0]["title"] = title
                s = self.seeded(strip_elements(*names))
                if first_selected:
                    s.elements[0].attributes = {"selected": True}
                with self.assertRaisesRegex(ValueError, "^Tab not confirmed$"):
                    s.act(self.click(target), 0)
                self.assertEqual(len(s.points()), 1)  # one input, never replayed

    def test_recycled_snapshot_index_never_retargets_another_tab(self):
        s = self.seeded(strip_elements("Inbox", "Docs"), retitle="Docs - Browser")
        capture = s.b.capture

        def read(mode, **kwargs):
            out = capture(mode, **kwargs)
            if mode == "som":  # Inbox closes after resolution; Docs takes its element index
                s.elements = strip_elements("Docs", "Other")
            return out

        s.b.capture = read
        with self.assertRaisesRegex(ValueError, "^Target changed$"):
            s.act(self.click("Inbox tab"), 0)
        self.assertFalse(s.points())

    def test_closed_duplicate_never_counts_its_selected_twin(self):
        left = tab("Inbox", key="L", selected=True)
        right = tab("Inbox", key="R", rect=(200, 0, 400, 30))
        reader = Reader({})
        reader.tabs = mock.Mock(side_effect=[[left, right], [left]])
        s = self.seeded([], reader=reader)
        with self.assertRaisesRegex(ValueError, "^Target changed$"):
            s.act(self.click("second Inbox tab"), 0)
        self.assertFalse(s.points())

    def test_uia_selection_needs_no_pixel_and_verifies_state(self):
        reader = Reader({10: ([tab("Docs", selected=True), tab("Twitter"),
                               tab("Twitter", strip="page", doc=True)], [])})
        s = self.seeded(strip_elements("Docs", "Twitter"), reader=reader)
        with mock.patch.object(s.b, "capture", wraps=s.b.capture) as captures:
            s.act(self.click("Twitter tab"), 0)
        self.assertFalse(any(call.kwargs.get("mode") == "som" for call in captures.call_args_list))
        self.assertFalse(s.points())
        self.assertEqual([c for c in reader.calls if c[0] == "select"], [("select", "strip/Twitter")])

    def test_uia_failure_falls_back_to_the_snapshot(self):
        reader = Reader({})
        reader.tabs = mock.Mock(side_effect=OSError("COM unavailable"))
        s = self.seeded(strip_elements("Docs", "Twitter", "Google", "Mail"), retitle="Twitter - Browser", reader=reader)
        s.act(self.click("Twitter tab"), 0)
        (point,) = s.points()
        self.assertTrue(200 <= point[1] < 258, point)

    def test_close_and_relative_tab_targets_keep_the_point_route(self):
        s = self.seeded([])
        s.act(self.click("next tab", 500, 500), 0)
        s.seed()
        s.act(self.click("Close tab", 500, 500), 0)
        self.assertEqual([p[1:3] for p in s.points()], [(500, 250), (500, 250)])

    def direct(self, s, op):
        """The direct-mode chain: focus_point -> check_target -> refresh_target -> act."""
        import asyncio

        from apps.desktop.scripts.windwalker import Session
        from apps.desktop.scripts.windwalker_intent import IntentGate

        with mock.patch.dict(os.environ, {"HUD_WINDWALKER_DIRECT": "1"}):
            s.focus_point(op, 0)
            asyncio.run(IntentGate.check_target(s, op, 0))
            asyncio.run(Session.refresh_target(s, op, 0))
            return s.act(op, 0)

    def test_a_tab_child_button_under_the_point_is_never_a_switch(self):
        # Docs 120-200 with its Close button at 182-196: x185 lands on Docs' Close.
        names = ("Docs", "X", "New York Times", "Inbox")
        for target in ("Inbox", "next tab", "Close Inbox tab", "Inbox page"):
            with self.subTest(target=target):
                s = self.seeded(strip_elements(*names))
                self.assertEqual(s.hit(s.elements, 185, 7).label, "Close")
                with self.assertRaisesRegex(ValueError, "^Ambiguous target$"):
                    self.direct(s, self.click(target, x=185))
                self.assertFalse(s.points())
                self.assertFalse([c for c in s.calls if c[0] == "click"])

    def test_close_binds_to_the_tab_that_owns_the_button(self):
        for target in ("Close Docs tab", "Close tab", "close button"):
            with self.subTest(target=target):
                s = self.seeded(strip_elements("Docs", "Inbox"))
                self.direct(s, self.click(target, x=185))
                self.assertEqual([p[1:3] for p in s.points()], [(185, 7)])

    def test_short_and_new_prefixed_titles_switch_by_name(self):
        for target, title, lo, hi in (("X tab", "X", 200, 262), ("New York Times tab", "New York Times", 280, 342)):
            with self.subTest(target=target):
                s = self.seeded(strip_elements("Docs", "X", "New York Times", "Inbox"), retitle=f"{title} - Browser")
                self.direct(s, self.click(target, x=185))
                (point,) = s.points()
                self.assertTrue(lo <= point[1] < hi and point[2] == 7, point)
        s = self.seeded(strip_elements("Docs", "X"))
        with self.assertRaisesRegex(ValueError, "^Tab not found$"):  # no aliases: X is not "Twitter"
            self.direct(s, self.click("Twitter tab", x=185))
        self.assertFalse(s.points())

    def test_element_only_driver_never_switches_by_clicking_another_tabs_close(self):
        for target, error in (("Inbox tab", "Ambiguous tab"), ("Close Inbox tab", "Ambiguous target")):
            s = self.seeded(strip_elements("Docs", "Inbox", "Inbox"))
            s.b._session.scope = False
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, error):
                s.act(self.click(target, x=185), 0)
            self.assertFalse([c for c in s.calls if c[0] == "click"])
            self.assertFalse(s.points())

    def test_spoken_group_overrides_a_wrong_twin_and_never_falls_back(self):
        s = self.seeded(strip_elements("Docs", "Budget - Pinned", "Budget - Part of group Work",
                                       "Budget - Part of group Home - Memory usage - 19 MB"))
        for group in ("Home", "Missing", "First Team"):
            s.turn_text = f"Go to the Budget tab in the {group} group. Set the project name."
            expected = (f"budget - part of group {group.lower()}", 0)
            self.assertEqual(s.tab_target(self.click("Budget tab", x=320)), expected)
            self.assertEqual(tabs.tab_request(f"Budget tab in the {group} group"), expected)
            self.assertIsNone(s.tab_target(self.click("button", x=320, y=650)))

    def test_spoken_duplicate_position_survives_a_model_target_without_it(self):
        s = self.seeded(strip_elements("Docs", "Maple Street Budget - Audio playing",
                                       "Maple Street Budget", "Maple Street Budget"))
        for position, ordinal in (("second", 2), ("last", -1), ("fourth", 4)):
            s.turn_text = f"Go to the {position} Maple Street budget tab. Set the project name to Blue Orchard."
            for target in ("Maple Street Budget tab", "first Maple Street Budget tab"):
                self.assertEqual(s.tab_target(self.click(target, x=390)), ("maple street budget", ordinal))
        self.assertIsNone(s.tab_target(self.click("button", x=320, y=650)))
        s.sent = [{"action": "click"}]
        self.assertEqual(s.tab_target(self.click("Maple Street Budget tab")), ("maple street budget", 0))

    def test_spoken_switch_overrides_near_match_only_on_strip(self):
        for words in ("Actually, no. Go to the Maple Street Budget tab instead.",
                      "Switch to the Maple Street Budget.",
                      "Switch to the Maple Street budget tab. Set the project name to Blue Orchard. Click save draft.",
                      "Switch to the Maple Street Budget tab and tell me the number you see on the page.",
                      "Actually, switch to the Street Budget instead. What's the number there?"):
            s = self.seeded(strip_elements("Docs", "Maple Street Budget", "Maple Street Budgets"),
                            retitle="Maple Street Budget - Browser")
            s.wins[0]["title"] = "Docs - Browser"
            s.turn_text = words
            self.assertIsNone(s.tab_target(self.click("button", x=320, y=650)))
            self.assertEqual(s.tab_target(self.click("Maple Street Budgets tab", x=320)),
                             ("maple street budget", 0))
            result = s.act(self.click("Maple Street Budgets", x=320), 0)
            self.assertIsInstance(result, tabs.SelectedTabWindow)
            self.assertTrue(200 <= s.points()[0][1] < 258)

    def test_spoken_compounds_keep_the_title_after_annotations(self):
        s = self.seeded(strip_elements("Docs", "Maple Street Budget", "Maple Street Budgets"))
        for tail in (" tab and set", " tab, set", " tab. Then update", ". Change", " tab. Put", " tab and then save"):
            with self.subTest(tail=tail):
                s.turn_text = "Go to Maple Street Budget" + tail + " the project name."
                s.sent = [{"action": "label"}, {"action": "clear"}]
                self.assertEqual(s.tab_target(self.click("Maple Street Budgets tab", x=320)),
                                 ("maple street budget", 0))
        s = self.seeded(strip_elements("Docs", "Design", "Design and Build"))
        s.turn_text = "Go to Design and Build tab and set the project name."
        self.assertEqual(s.tab_target(self.click("Design tab", x=320)), ("design and build", 0))

    def test_followup_field_does_not_rescan_or_reuse_first_tab(self):
        s = self.seeded(strip_elements("Docs", "Maple Street Budget"))
        s.turn_text = "Switch to the Maple Street Budget tab. Set the project name."
        s.sent = [{"action": "click", "x": 180, "y": 14}]
        s.tab_reader = lambda: self.fail("field click re-enumerated tab strip")
        self.assertIsNone(s.tab_target(self.click("Project name", x=320, y=650)))
        self.assertEqual(s.tab_target(self.click("Docs tab", x=120)), ("docs", 0))

    def test_risk_context_describes_the_named_tab(self):
        s = self.seeded(strip_elements("Docs", "Twitter", "Google", "Mail"))
        op = self.click("Twitter tab")
        x, y = s.align_tab(op, s.elements, *s.native_point(op))
        self.assertTrue(200 <= x < 258 and y == 7, (x, y))


class WorkerReasons(unittest.TestCase):
    def test_tab_refusals_reach_the_model_with_fixed_hints(self):
        from apps.desktop.scripts.windwalker import PRE_DISPATCH_REASONS, REFUSAL_HINTS, refusal_reason

        for reason in ("Ambiguous tab", "Tab not found", "Tab not confirmed"):
            self.assertEqual(refusal_reason(ValueError(reason)), reason)
            self.assertIn(reason, REFUSAL_HINTS)
        self.assertLessEqual({"Ambiguous tab", "Tab not found"}, PRE_DISPATCH_REASONS)
        self.assertNotIn("Tab not confirmed", PRE_DISPATCH_REASONS)  # a click was sent


class Requests(unittest.TestCase):
    def test_tab_request_parsing(self):
        self.assertEqual(tabs.tab_request("Twitter tab"), ("twitter", 0))
        self.assertEqual(tabs.tab_request("switch to the Inbox tab"), ("inbox", 0))
        self.assertEqual(tabs.tab_request("second Inbox tab"), ("inbox", 2))
        self.assertEqual(tabs.tab_request("Inbox tab 3"), ("inbox", 3))
        self.assertEqual(tabs.tab_request("X tab"), ("x", 0))
        self.assertEqual(tabs.tab_request("New York Times tab"), ("new york times", 0))
        for generic in ("next tab", "Close tab", "new tab", "open a new tab", "New tab button", "tab", "third tab",
                        "Search box", "a tab", "Close X tab"):
            self.assertIsNone(tabs.tab_request(generic), generic)


if __name__ == "__main__":
    unittest.main()

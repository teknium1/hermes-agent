"""X11 named-tab clicks: re-aim at the named tab from a fresh accessibility read, keep clear of
overlapping neighbours, and verify the outcome through the window title (never claim a wrong tab)."""

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from apps.desktop.scripts import windwalker_tabs as tabs
from tests.desktop.test_windwalker_screen import OWNER, Fake, row

BROWSER = 0x60
NAMES = ["Alpha", "Beta", "Gamma", "Gamma copy"]


def strip(names, left=0, width=200, step=182, height=40):
    """Tab boxes overlap by width - step px, as real browser tab strips do."""
    return [(n, (left + i * step, 0, width, height)) for i, n in enumerate(names)]


class TabFake(Fake):
    """A browser: AX lists page tabs; a click selects the topmost (right-most) tab box under the
    pointer, as overlapping tabs do, and the window title follows the selected tab."""

    suffix = " - Browser"
    _heard = ""
    popup = None  # a same-process card over the strip whose title names no tab

    def __init__(self, ax_strip, real_strip=None, selected="Alpha"):
        self.ax_strip, self.real_strip = ax_strip, real_strip or ax_strip
        self.selected = selected
        super().__init__(self.all_rows(), [BROWSER], active=BROWSER)

    def browser_row(self):
        return row(BROWSER, 600, 0, 0, 1000, 500, "chromium.Chromium", self.selected + self.suffix)

    def all_rows(self):
        return [self.browser_row()] + ([self.popup] if self.popup else [])

    def props(self, wid):
        p = super().props(wid)
        title = next((r.split(None, 9)[9] for r in self.rows if int(r.split()[0], 16) == int(wid)), "")
        return {**p, "_NET_WM_NAME": f'"{title}"'}

    def capture(self, **k):
        if k.get("mode") == "ax":
            self.calls.append(("ax", k.get("window_id")))
            return SimpleNamespace(elements=[
                SimpleNamespace(role="page tab", label=n, bounds=b, index=i, attributes={})
                for i, (n, b) in enumerate(self.ax_strip)])
        return super().capture(**k)

    def xd(self, *args):
        out = super().xd(*args)
        if args[0] == "mousemove":
            x, y = int(args[1]), int(args[2])
            hit = [n for n, (l, t, w, h) in self.real_strip if l <= x < l + w and t <= y < t + h]
            if hit:
                self.selected = hit[-1]
                self.rows = self.all_rows()
        return out

    def clicks(self):
        return [(int(c[2]), int(c[3])) for c in self.calls if c[:2] == ("xd", "mousemove")]


def click_at(x, y, **extra):
    return {"action": "click", "x": x, "y": y * 2, **extra}  # screen 1000x500: y in thousandths


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class NamedTabClick(unittest.TestCase):
    def fake(self, heard, **kw):
        s = TabFake(strip(NAMES), **kw)
        s._heard = heard
        s.see()
        return s

    def test_point_in_overlap_with_neighbour_still_selects_the_spoken_tab(self):
        s = self.fake("switch to the Beta tab")
        s.act(click_at(375, 20), 0)  # inside Beta's box, 7 px into Gamma's overlapping box
        self.assertEqual(s.selected, "Beta")

    def test_stale_point_is_reaimed_at_the_spoken_tab(self):
        s = self.fake("go to the Gamma tab")
        s.act(click_at(273, 20), 0)  # model aimed at where Gamma used to be: Beta is there now
        self.assertEqual(s.selected, "Gamma")
        self.assertEqual(len(s.clicks()), 1)

    def test_exact_inactive_tab_beats_partial_active_title_for_focus(self):
        s = TabFake(strip(["Beta Archive", "Beta"]), selected="Beta Archive")
        s.see()
        s.act({"action": "focus", "text": "Beta"}, 0)
        self.assertEqual(s.selected, "Beta")

    def test_selected_tab_is_not_clicked_again_on_a_stale_point(self):
        s = self.fake("switch to the Beta tab", selected="Beta", real_strip=strip(["Alpha", "Gamma", "Beta"]))
        s.act(click_at(265, 20, target="Beta tab"), 0)
        self.assertEqual(s.clicks(), [])
        self.assertEqual(s.selected, "Beta")

    def test_exact_title_beats_a_longer_title_containing_it(self):
        s = self.fake("", )
        s.act(click_at(640, 20, target="Gamma tab"), 0)
        self.assertEqual(s.selected, "Gamma")

    def test_verified_selection_is_recorded_for_the_receipt(self):
        s = self.fake("switch to the Beta tab")
        result = s.act(click_at(375, 20), 0)
        self.assertIsInstance(result, tabs.SelectedTabWindow)

    def test_title_evidence_skips_a_card_over_the_strip(self):
        s = self.fake("switch to the Beta tab")
        s.popup = row(0x61, 600, 0, 0, 1000, 60, "chromium.Chromium", "Preview card")
        s.rows, s.stack, s.transient = s.all_rows(), [BROWSER, 0x61], {0x61: BROWSER}
        s.see()
        result = s.act(click_at(375, 20), 0)  # the card is the window under the pointer
        self.assertEqual(s.selected, "Beta")
        self.assertIsInstance(result, tabs.SelectedTabWindow)

    def test_wrong_tab_after_the_click_is_reported_not_claimed(self):
        # The strip moved between the accessibility read and the click: the click lands on Alpha.
        moved = strip(["Gamma", "Alpha", "Beta", "Gamma copy"])
        s = TabFake(strip(NAMES), real_strip=moved, selected="Gamma copy")
        s._heard = "switch to the Beta tab"
        s.see()
        with self.assertRaisesRegex(ValueError, "^Wrong tab$"):
            s.act(click_at(280, 20), 0)
        self.assertEqual(len(s.clicks()), 1)  # one click, never retried

    def test_unnamed_target_refuses_before_any_click(self):
        s = self.fake("")
        with self.assertRaisesRegex(ValueError, "^Tab not found$"):
            s.act(click_at(100, 20, target="Delta tab"), 0)
        self.assertEqual(s.clicks(), [])

    def test_spoken_group_survives_shortened_target_and_missing_group_never_clicks_twin(self):
        names = ["Alpha", "Inbox - Part of group Home", "Inbox - Part of group Work"]
        for target in ("", "Inbox tab"):
            s = TabFake(strip(names))
            s._heard = "Go to the Inbox tab in the Work group. Set the name to Blue Orchard."
            s.see()
            op = click_at(260, 20, target=target)
            self.assertEqual(s.plan_tab_click(op, 260, 20, s.target(260, 20))[2].name, names[2])
            s._heard = "Go to the Inbox tab in the Sales group."
            with self.assertRaisesRegex(ValueError, "Tab not found"):
                s.act(op, 0)
            self.assertEqual(s.clicks(), [])
            s.__dict__["sent"] = [{"action": "click"}]
            self.assertIsNone(s.tab_request_for(click_at(260, 20)))

    def test_spoken_position_beats_an_omitted_or_wrong_model_position(self):
        s = TabFake(strip(["Alpha", "Bills", "Bills", "Bills"]))
        s.see()
        for word, index in (("second", 2), ("last", 3)):
            s._heard = f"Go to the {word} Bills tab and tell me the first code."
            for target in ("", "Bills tab", "first Bills tab"):
                op = click_at(260, 20, target=target)
                _, _, picked, found = s.plan_tab_click(op, 260, 20, s.target(260, 20))
                self.assertEqual(picked, found[index])
        s._heard = "Go to the fourth Bills tab."
        with self.assertRaisesRegex(ValueError, "Tab not found"):
            s.act(click_at(260, 20), 0)
        self.assertFalse(s.clicks())

    def test_literal_first_aid_is_not_the_first_aid_tab_by_position(self):
        s = TabFake(strip(["Alpha", "Aid", "First Aid"]))
        s._heard = "Switch to the First Aid tab."
        s.see()
        s.act(click_at(260, 20, target="Aid tab"), 0)
        self.assertEqual(s.selected, "First Aid")

    def test_spoken_name_without_match_keeps_the_models_point(self):
        s = self.fake("switch to the Delta tab")
        s.act(click_at(100, 20), 0)
        self.assertEqual(s.clicks(), [(100, 20)])

    def test_spoken_tab_name_does_not_move_a_click_off_the_strip(self):
        s = self.fake("in the Beta tab press the button")
        s.act(click_at(500, 300), 0)
        self.assertEqual(s.clicks(), [(500, 300)])
        self.assertNotIn(("ax", BROWSER), s.calls)

    def test_title_that_does_not_follow_tabs_leaves_outcome_unverified(self):
        s = self.fake("switch to the Beta tab")
        s.suffix = ""
        s.selected = "Workspace"
        s.rows = [s.browser_row()]
        s.real_strip = []  # click changes nothing visible in the title
        s.act(click_at(375, 20), 0)  # no title evidence: no error, no claim
        self.assertEqual(len(s.clicks()), 1)


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class FocusNamedTab(unittest.TestCase):
    def test_focus_naming_an_inactive_tab_selects_and_verifies_it(self):
        s = TabFake(strip(NAMES))
        s.see()
        s.act({"action": "focus", "text": "Beta"}, 0)
        self.assertEqual(s.selected, "Beta")
        self.assertEqual(s.expected, str(BROWSER))

    def test_focus_with_no_window_or_tab_match_sends_nothing(self):
        s = TabFake(strip(NAMES))
        s.see()
        with self.assertRaisesRegex(ValueError, "^No window$"):
            s.act({"action": "focus", "text": "Delta"}, 0)
        self.assertEqual(s.clicks(), [])

    def test_focus_naming_two_equal_tabs_is_ambiguous(self):
        s = TabFake(strip(["Inbox", "Inbox", "Gamma"]), selected="Gamma")
        s.see()
        with self.assertRaisesRegex(ValueError, "^Ambiguous window$"):
            s.act({"action": "focus", "text": "Inbox"}, 0)
        self.assertEqual(s.clicks(), [])


class Helpers(unittest.TestCase):
    def tab(self, name, rect):
        return tabs.Tab(name=name, key=name, strip="som", in_document=False, selected=None, hwnd=1, pid=1, rect=rect)

    def test_title_is_strict_about_longer_sibling_titles(self):
        self.assertTrue(tabs.title_is("Report - Browser", "Report"))
        self.assertFalse(tabs.title_is("Report copy - Browser", "Report"))
        self.assertFalse(tabs.title_is("Report (old) - Browser", "Report"))
        self.assertTrue(tabs.title_is("(3) Inbox - Browser", "Inbox"))

    def test_clear_point_avoids_overlapping_neighbours(self):
        a, b, c = (self.tab(n, (l, 0, l + 200, 40)) for n, l in (("a", 0), ("b", 182), ("c", 364)))
        point = tabs.clear_point(b, [a, b, c])
        assert point is not None
        x, _ = point
        self.assertTrue(200 + 4 <= x < 364 - 4)


if __name__ == "__main__":
    unittest.main()

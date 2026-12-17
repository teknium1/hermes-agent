"""Scoped native AT-SPI tab-strip read (X11): proof checks, timeouts and fallback to the driver."""
import sys
import time

import pytest

from apps.desktop.scripts import windwalker_atspi as A
from apps.desktop.scripts import windwalker_screen as WS
from apps.desktop.scripts import windwalker_tabs as T

GEO = (0, 0, 1600, 1000)


def reply(*tabs, frames=1):
    return {"frames": frames, "tabs": [dict(name=n, rect=r, buttons=b, showing=True) for n, r, b in tabs]}


def test_duplicate_title_requires_fresh_selection_of_exact_twin():
    from types import SimpleNamespace
    data = reply(*[(name, [10 + i * 200, 5, 190, 30], []) for i, name in enumerate(("Home", "Bills", "Bills"))])
    strip = A.strip_tabs(data, 7, 42, GEO)
    screen = SimpleNamespace(window_title=lambda wid: "Bills - Chromium",
                             native_strip=lambda pid, wid: A.strip_tabs(data, wid, pid, GEO),
                             rt=lambda: SimpleNamespace(log=lambda *args, **kw: None))
    def verify():
        return WS.DesktopScreen.verify_tab(screen, strip[2], strip, "Home - Chromium", 7, 0, timeout=0)
    for selected in ((), (1,), (1, 2), (2,)):
        for i, item in enumerate(data["tabs"]):
            item["selected"] = i in selected
        if selected == (2,):
            assert verify()
        else:
            with pytest.raises(ValueError, match="Tab not confirmed"):
                verify()


def test_strip_tabs_builds_tabs_with_close_button_blockers():
    got = A.strip_tabs(reply(("Alpha", [10, 5, 200, 30], [[180, 10, 16, 16]]),
                             ("Beta", [205, 5, 200, 30], [])), 7, 42, GEO)
    assert [t.name for t in got] == ["Alpha", "Beta"]
    assert got[0].rect == (10, 5, 210, 35) and got[0].blockers == ((180, 10, 196, 26),)
    assert got[0].strip == "atspi" and got[0].hwnd == 7 and got[0].pid == 42
    assert got[0].selected is None  # absent selection state is not proof
    x, _ = T.clear_point(got[0], got)
    assert x < 180 - 4  # aimed clear of the close button


@pytest.mark.parametrize("bad", [None, {}, {"frames": 0}, {"frames": 2, "tabs": []}, {"error": "Timeout"}])
def test_unproven_reply_is_none(bad):
    assert A.strip_tabs(bad, 7, 42, GEO) is None


def test_tab_outside_the_x_window_refuses_the_whole_strip():
    assert A.strip_tabs(reply(("Alpha", [10, 5, 200, 30], []), ("Far", [1900, 5, 200, 30], [])), 7, 42, GEO) is None


def test_duplicate_titles_stay_ambiguous_and_ordinals_follow_order():
    got = A.strip_tabs(reply(("Inbox", [10, 5, 200, 30], []), ("Inbox", [205, 5, 200, 30], [])), 7, 42, GEO)
    with pytest.raises(T.TabError):
        T.resolve(got, "Inbox", 0, scope="strip")
    assert T.resolve(got, "Inbox", 2, scope="strip").rect[0] == 205


def test_partial_strip_and_cross_reader_identity():
    raw = reply(("Inbox", [10, 5, 200, 30], []), ("Draft", [215, 5, 200, 30], []))
    got = A.strip_tabs(raw, 7, 42, GEO)
    assert got
    first, second = got
    fresh = first._replace(strip="som", key="som/5")
    assert A.after_raise([fresh], first, [first, second]) == [fresh]
    assert not A.after_raise([fresh._replace(pid=43)], first, [first, second])
    assert not A.after_raise([fresh], first, [first, second._replace(name="Inbox")])
    raw["tabs"][0]["showing"] = False
    hidden = A.strip_tabs(raw, 7, 42, GEO)
    assert hidden and [t.enabled for t in hidden] == [False, True]  # kept, never aimed


def test_tab_groups_keep_titles_twins_and_hidden_tabs():
    # Labels and boxes as real Chromium exposes a strip with groups Acme, Billing and collapsed Archive.
    raw = reply(("Invoice 2026-03 Acme", [238, 0, 224, 41], []),
                ("Invoice 2026-03 Acme copy - Part of group Acme", [507, 0, 224, 41], []),
                ("Invoice 2026-03 Acme - Part of group Billing", [713, 0, 224, 41], []),
                ("Gamma Quarry - Part of group Archive", [994, 0, 18, 41], []),
                ("Report - Q3 - Part of unnamed group", [994, 0, 224, 41], []))
    raw["tabs"][3]["showing"] = False  # inside the collapsed group
    got = A.strip_tabs(raw, 7, 42, GEO)
    assert got and len(got) == 5
    with pytest.raises(T.TabError):
        T.resolve(got, "Invoice 2026-03 Acme", 0, scope="strip")  # a grouped twin is still a twin
    assert T.resolve(got, "Invoice 2026-03 Acme", 2, scope="strip") is got[2]
    assert T.title_tabs("Invoice 2026-03 Acme copy - Chromium", got) == [got[1]]
    assert T.title_tabs("Report - Q3 - Chromium", got) == [got[4]]
    with pytest.raises(T.TabError):
        T.resolve(got, "Gamma Quarry", 0, scope="strip")  # collapsed: nothing to click
    assert T.clear_point(got[4], got)[0] >= 1012  # aimed clear of the hidden tab's box
    assert A.frame_named("Invoice 2026-03 Acme copy - Part of group Acme - Chromium", "Invoice 2026-03 Acme copy - Chromium")
    assert A.frame_named("Report - Q3 - Part of unnamed group - Chromium", "Report - Q3 - Chromium")
    assert not A.frame_named("Inbox - Mail - Chromium", "Inbox - Chromium")
    assert A.frame_named("Inbox - Audio playing - Chromium", "Inbox - Chromium")
    assert A.frame_named("Inbox - Pinned - Audio muted - Memory usage - 32 MB - Chromium", "Inbox - Chromium")
    assert not A.frame_named("Inbox - Audio muted - Chromium", "inbox - Chromium")
    assert not A.frame_named("Inbox - Audio muted - Chromium", "Inbox - Chrome")


class FakeProc:
    """In-process stand-in for the helper: real pipes, a thread playing the helper's side."""

    def __init__(self, script):
        import json, os, threading
        r_in, self._w_in = os.pipe()
        self._r_out, w_out = os.pipe()
        self.stdin = os.fdopen(self._w_in, "wb")
        self.stdout = os.fdopen(self._r_out, "rb")
        self.dead = False
        reader, writer = os.fdopen(r_in, "rb"), os.fdopen(w_out, "wb")

        def say(obj):
            writer.write((json.dumps(obj) + "\n").encode())
            writer.flush()

        def run():
            try:
                with writer:
                    script(say, reader)
            except (OSError, ValueError):
                pass

        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        return 0 if self.dead else None

    def kill(self):
        self.dead = True
        for f in (self.stdin, self.stdout):
            try:
                f.close()
            except OSError:
                pass

    def wait(self, timeout=None):
        return 0


def use(monkeypatch, script):
    started = []

    def popen(argv, **kw):
        assert argv[1:3] == ["-I", A.__file__] and argv[3] == "--serve"
        started.append(FakeProc(script))
        return started[-1]

    monkeypatch.setenv("DISPLAY", ":999")
    monkeypatch.setattr(A.os.path, "isfile", lambda p: True)
    monkeypatch.setattr(A.sp, "Popen", popen)
    return started


def test_reader_round_trip_and_late_answer_is_dropped(monkeypatch):
    import json

    def helper(say, stdin):
        say({"ready": True})
        for n, line in enumerate(stdin):
            r = json.loads(line)
            if n == 1:
                time.sleep(0.5)  # health: allow HX013 -- intentionally deliver a stale reply after the reader timeout
            say({"id": r["id"], "frames": 1, "tabs": []})

    started = use(monkeypatch, helper)
    r = A.StripReader(pythons=["/host/python3"], timeout=0.2)
    try:
        assert r.read(1, "T") == {"id": 1, "frames": 1, "tabs": []}
        t = time.monotonic()
        assert r.read(1, "T") is None and time.monotonic() - t < 0.4
        assert r.proc is None and started[0].dead  # its late line can never answer a later request
        assert r.read(1, "T")["id"] == 3 and len(started) == 2  # a fresh helper, fresh read
    finally:
        r.close()


def test_reader_without_bindings_disables_itself(monkeypatch):
    started = use(monkeypatch, lambda say, stdin: None)  # exits before "ready" (no gi/Atspi)
    r = A.StripReader(pythons=["/host/python3"])
    assert r.read(1, "T") is None and r.broken
    assert r.read(1, "T") is None and len(started) == 1
    assert A.StripReader(pythons=[]).read(1, "") is None


class Screen(WS.DesktopScreen):
    def __init__(self, native):
        self._native = native
        self.ax_calls = 0
        self.logs = []

    def rt(self):
        return type("RT", (), {"log": lambda _s, kind, **kw: self.logs.append((kind, kw))})()

    def windows(self):
        return [["0x7", "0", "42", "0", "0", "1600", "1000", "chromium.Chromium", "h", "Alpha - Chromium"]]

    def window_title(self, wid):
        return "Alpha - Chromium"

    def ax_capture(self, pid, wid):
        self.ax_calls += 1
        raise RuntimeError("cua-driver window unknown")


class Reader:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def read(self, pid, title):
        self.asked.append((pid, title))
        return self.answer


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="X11 path")
def test_screen_prefers_native_strip_and_skips_the_driver_walk():
    s = Screen(None)
    s._atspi = Reader(reply(("Alpha", [10, 5, 200, 30], [])))
    got = s.strip_tabs(42, 7)
    assert [t.name for t in got] == ["Alpha"] and s.ax_calls == 0
    assert s._atspi.asked == [(42, "Alpha - Chromium")]
    kind, kw = s.logs[-1]
    assert kind == "tab_read" and kw["tabs"] == 1 and "Alpha" not in repr(kw)  # counts only


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="X11 path")
@pytest.mark.parametrize("answer", [None, {"frames": 2}, {"frames": 1, "tabs": []}])
def test_screen_falls_back_to_driver_when_native_cannot_prove_the_strip(answer, monkeypatch):
    monkeypatch.setattr(WS.time, "sleep", lambda _s: None)
    s = Screen(None)
    s._atspi = Reader(answer)
    assert s.strip_tabs(42, 7) == [] and s.ax_calls == 1  # the driver capture still runs


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="X11 path")
def test_screen_never_reads_a_window_of_another_process():
    s = Screen(None)
    s._atspi = Reader(reply(("Alpha", [10, 5, 200, 30], [])))
    assert s.native_strip(99, 7) is None and s._atspi.asked == []

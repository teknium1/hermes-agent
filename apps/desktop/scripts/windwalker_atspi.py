"""Scoped native AT-SPI read of one X11 window's tab strip (Linux only).

The driver's AX capture walks a browser's whole accessibility tree, web content included, to
find a few tab items (~0.6 s for one Chromium window). A named-tab click needs only the tab
strip of one window, so this asks AT-SPI directly: the application with that pid, its one frame
whose name is the window's own title, and that frame's page-tab lists, never entering web
documents.

The worker's interpreter ships without GObject bindings, so the read runs in a small
long-lived helper on the host's own Python (the one AT-SPI itself is packaged for), spoken to
over pipes, one JSON request per line. Every request is a fresh read: nothing is cached.
Any doubt (no helper, no bus, no matching frame, two matching frames, extents outside the
window, a timeout) answers ``None`` and the caller falls back to the driver's capture.
Tab names stay in this process; callers only log counts.
"""
from __future__ import annotations

import json
import os
import re
import select
import subprocess as sp
import sys
import threading
import time
from typing import Any, Optional, Sequence

HELPER_PYTHONS = ("/usr/bin/python3",)
READ_TIMEOUT_S = 0.6
START_TIMEOUT_S = 3.0
MAX_TABS = 200
MAX_NODES = 4000  # browser chrome only; web documents are never entered
# Chromium appends tab-group membership to a grouped tab's accessible name and to its frame's name,
# never to the X window title: "Inbox - Part of group Work", "Inbox - Part of unnamed group".
GROUP_SUFFIX = re.compile(r"\s+[-–—]\s+part of (?:unnamed group|group\b.*)$", re.IGNORECASE | re.DOTALL)
_STATUS = re.compile(r"\s+[-–—]\s+(?:(?:high )?memory usage(?:\s*[-–—]|:)\s*[\d.,]+\s*[kmgt]?b|"
                     r"(?:inactive tab\s+[-–—]\s+)?[\d.,]+\s*[kmgt]?b freed up|inactive tab)$", re.IGNORECASE)
_PINNED = re.compile(r"\s+[-–—]\s+pinned$", re.IGNORECASE)
_ALERT = re.compile(
    r"\s+[-–—]\s+(?:audio playing|audio muted|network error|crashed|"
    r"(?:camera(?: (?:and|or) microphone)?|microphone) recording|(?:tab|desktop) content shared|"
    r"video playing in picture-in-picture mode|permission requested, press F6 to respond)$", re.IGNORECASE)


def without_tab_status(text: str) -> str:
    """Remove Chrome's outer accessibility annotations in reverse order, preserving group and case."""
    return _PINNED.sub("", _ALERT.sub("", _STATUS.sub("", text)))


def frame_named(name: str, title: str) -> bool:
    """A frame's accessible name names the X window ``title``: equal, or equal once the active
    tab's status and group membership are removed from the tab part (``Inbox - Part of group Work - App``)."""
    if name == title:
        return True
    head, sep, app = title.rpartition(" - ")
    if not sep or not name.endswith(sep + app):
        return False
    inner = without_tab_status(name[: -len(sep + app)])
    return inner == head or GROUP_SUFFIX.sub("", inner) == head


# ----- helper side (host Python with gi + Atspi) ---------------------------------------------
def _serve() -> None:  # pragma: no cover - runs in the host interpreter
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi, GLib

    R = Atspi.Role
    SKIP = {R.DOCUMENT_WEB, R.DOCUMENT_FRAME, R.EMBEDDED, R.INTERNAL_FRAME}
    SCREEN = Atspi.CoordType.SCREEN

    def ext(o):
        e = o.get_extents(SCREEN)
        return [e.x, e.y, e.width, e.height]

    def read(pid, title):
        desk = Atspi.get_desktop(0)
        apps = [desk.get_child_at_index(i) for i in range(desk.get_child_count())]
        apps = [a for a in apps if a is not None and a.get_process_id() == pid]
        frames = []
        for app in apps:
            for i in range(app.get_child_count()):
                f = app.get_child_at_index(i)
                if f is not None and f.get_role() == R.FRAME and frame_named(f.get_name() or "", title):
                    frames.append(f)
        if len(frames) != 1:
            return {"frames": len(frames)}
        frame = frames[0]
        tabs, seen, stack = [], 0, [(frame, False)]
        while stack:
            node, in_strip = stack.pop()
            seen += 1
            if seen > MAX_NODES:
                return {"error": "too_large"}
            role = node.get_role()
            if role in SKIP:
                continue
            kids = [node.get_child_at_index(i) for i in range(node.get_child_count())]
            if any(k is None for k in kids):
                return {"error": "partial_tree"}
            if in_strip or role == R.PAGE_TAB_LIST:
                for k in reversed(kids):
                    if k.get_role() != R.PAGE_TAB:
                        stack.append((k, True))
                        continue
                    states = k.get_state_set()
                    buttons = []
                    sub = [k]
                    while sub and len(buttons) < 8:
                        n = sub.pop()
                        for j in range(n.get_child_count()):
                            c = n.get_child_at_index(j)
                            if c is None:
                                continue
                            if c.get_role() == R.PUSH_BUTTON:
                                buttons.append(ext(c))
                            sub.append(c)
                    tabs.append({"name": k.get_name() or "", "rect": ext(k), "buttons": buttons,
                                 "selected": bool(states.contains(Atspi.StateType.SELECTED)),
                                 "showing": bool(states.contains(Atspi.StateType.SHOWING))})
                    if len(tabs) > MAX_TABS:
                        return {"error": "too_many"}
                continue
            stack.extend((k, False) for k in reversed(kids))
        tabs.sort(key=lambda tab: tab["rect"][0])
        return {"frames": 1, "frame": ext(frame), "tabs": tabs, "nodes": seen}

    out = sys.stdout
    out.write(json.dumps({"ready": True}) + "\n")
    out.flush()
    for line in sys.stdin:
        req = None
        reply: dict
        try:
            req = json.loads(line)
            reply = read(int(req["pid"]), str(req["title"]))
        except (GLib.Error, AttributeError, TypeError, KeyError, ValueError, RuntimeError, OSError) as exc:
            reply = {"error": type(exc).__name__}
        reply["id"] = req.get("id") if isinstance(req, dict) else None
        out.write(json.dumps(reply) + "\n")
        out.flush()


# ----- worker side -------------------------------------------------------------------------
class StripReader:
    """One long-lived helper; ``read`` returns tab dicts or ``None`` (use the driver instead)."""

    def __init__(self, pythons: Sequence[str] = HELPER_PYTHONS, timeout: float = READ_TIMEOUT_S):
        self.pythons, self.timeout = tuple(pythons), timeout
        self.proc: Optional[sp.Popen] = None
        self.broken = False
        self.lock = threading.Lock()
        self.seq = 0
        self.buf = b""

    def _line(self, deadline: float) -> Optional[dict]:
        proc = self.proc
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if proc is None or proc.stdout is None or left <= 0:
                return None
            ready, _, _ = select.select([proc.stdout], [], [], left)
            if not ready:
                return None
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                return None
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        try:
            return json.loads(line)
        except ValueError:
            return None

    def _start(self) -> bool:
        if self.proc is not None and self.proc.poll() is None:
            return True
        if self.broken or not sys.platform.startswith("linux") or not os.environ.get("DISPLAY"):
            return False
        for py in self.pythons:
            if not os.path.isfile(py):
                continue
            try:
                self.proc = sp.Popen([py, "-I", os.path.abspath(__file__), "--serve"],
                                     stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.DEVNULL,
                                     close_fds=True)
            except OSError:
                continue
            self.buf = b""
            hello = self._line(time.monotonic() + START_TIMEOUT_S)
            if hello and hello.get("ready"):
                return True
            self.close()
        self.broken = True  # no usable host bindings: stop trying for this worker
        return False

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError, sp.SubprocessError):
                pass

    def read(self, pid: int, title: str) -> Optional[dict]:
        if not title:
            return None  # an untitled window cannot be told apart from its siblings
        with self.lock:
            if not self._start() or self.proc is None or self.proc.stdin is None:
                return None
            self.seq += 1
            try:
                self.proc.stdin.write((json.dumps({"id": self.seq, "pid": int(pid), "title": title}) + "\n").encode())
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self.close()
                return None
            reply = self._line(time.monotonic() + self.timeout)
            if reply is None or reply.get("id") != self.seq:
                self.close()  # a late answer must never be read as the next request's
                return None
            return reply


def after_raise(strip, target, basis):
    """Snapshot keys are reader-local. Only a unique title can cross readers."""
    from . import windwalker_tabs as tabs

    if not strip or strip[0].strip == target.strip:
        return tabs.match(strip, target, basis)
    if {strip[0].strip, target.strip} != {"som", "atspi"} or len(tabs.twins(basis, target)) != 1:
        return []
    return [t for t in tabs.twins(strip, target._replace(strip=strip[0].strip)) if t.pid == target.pid]


def strip_tabs(reply: Optional[dict], hwnd: int, pid: int, geometry: Sequence[int]) -> Optional[list]:
    """``Tab`` list from a helper reply, or ``None`` when the reply does not prove it is
    this window's strip: tabs must sit inside the X window's own geometry ``(x, y, w, h)``."""
    from .windwalker_tabs import Tab

    if not reply or reply.get("frames") != 1 or "tabs" not in reply:
        return None
    gx, gy, gw, gh = (int(v) for v in geometry)
    slack = 16
    out = []
    for i, t in enumerate(reply["tabs"]):
        x, y, w, h = (int(v) for v in t["rect"])
        if not t.get("showing", True):
            # In a collapsed group (or scrolled off the strip): it still counts for ambiguity and
            # ordinal positions (dropping it changes both), but it is disabled, so never aimed at.
            out.append(Tab(name=str(t.get("name", "")), key=f"atspi/{i}", strip="atspi", in_document=False,
                           selected=None, hwnd=hwnd, pid=pid, rect=(x, y, x + max(w, 0), y + max(h, 0)),
                           enabled=False, index=i))
            continue
        if w <= 0 or h <= 0:
            return None  # a showing tab without a box: the read is not trustworthy
        if not (gx - slack <= x and x + w <= gx + gw + slack and gy - slack <= y and y + h <= gy + gh + slack):
            return None  # coordinates do not belong to this window: never aim with them
        blockers = tuple((bx, by, bx + bw, by + bh) for bx, by, bw, bh in (tuple(int(v) for v in b) for b in t.get("buttons", ()))
                         if bw > 0 and bh > 0 and bw * bh < w * h and x <= bx + bw / 2 < x + w and y <= by + bh / 2 < y + h)
        out.append(Tab(name=str(t.get("name", "")), key=f"atspi/{i}", strip="atspi", in_document=False,
                       selected=t.get("selected") if isinstance(t.get("selected"), bool) else None,
                       hwnd=hwnd, pid=pid, rect=(x, y, x + w, y + h),
                       blockers=blockers, index=i))
    if out and not any(t.enabled for t in out):
        return None  # nothing on this strip can be aimed at
    return out


if __name__ == "__main__" and sys.argv[1:] == ["--serve"]:  # pragma: no cover
    _serve()

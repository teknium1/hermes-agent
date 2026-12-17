"""Semantic tab selection for Windwalker by spoken tab title (Windows first, app-agnostic).

A spoken "Twitter tab" is a name, not a point: the model's coordinates for a thin tab strip are
routinely one or two tabs off. This module resolves the name against every tab of one window and
selects exactly one, then reports evidence that it is now selected.

Sources, best first:
- ``UiaReader`` (Windows UI Automation over ctypes): real hierarchy and selection state. Tabs in the
  window chrome (``in_document`` False) are kept apart from tabs inside page/document content, and
  selection uses the SelectionItem pattern, so no pixel is clicked and no Close button can be hit.
- ``som_tabs`` (the driver's flat SOM snapshot): names and bounds only. Selection is by a physical
  click at ``safe_point`` (clear of child Close/Mute buttons) and evidence is the window title.

Rules (no app or site names anywhere):
- Matching tiers: exact title, then title followed by a separator (``Inbox - Mail``), then a whole
  word/phrase inside the title (3+ characters). The first tier with any match decides; more than one
  match in that tier is ambiguous and refused, never "first wins".
- Window-chrome tabs win over document tabs; document tabs are read only when no chrome tab matches.
- An ordinal in the request (``second Inbox tab``, ``Inbox tab 2``, ``last Inbox tab``) picks among
  equal matches in left-to-right order; that is the actionable resolution an ambiguity refusal asks for.
- Errors reuse the worker's fixed refusal strings (``str(exc)``); ``exc.code`` / ``exc.matches`` carry
  the detail for callers. Nothing returned to the model contains screen text.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from typing import Any, Callable, Iterable, NamedTuple, Optional, Sequence

from .windwalker_atspi import GROUP_SUFFIX, without_tab_status


class Tab(NamedTuple):
    name: str
    key: str  # stable identity within one reader snapshot series (UIA runtime id, or strip/index)
    strip: str  # identity of the containing tab strip
    in_document: bool  # inside page/document content rather than the window's own chrome
    selected: Optional[bool]  # None: the source does not expose selection state
    hwnd: int
    pid: int
    rect: tuple[int, int, int, int]  # left, top, right, bottom in physical screen pixels
    blockers: tuple[tuple[int, int, int, int], ...] = ()  # child buttons (Close, Mute) to keep clear of
    enabled: bool = True
    index: int = 0  # driver SOM element index when the source is the SOM snapshot


class SelectedTabWindow(int):
    """Window id returned only after checking the requested tab is selected."""


class UnchangedTabWindow(SelectedTabWindow):
    """Active strip tab was reconfirmed without navigating or changing windows."""


def needs_tab_replan(result, following, followup, observed):
    # Only an idempotent check of the visible strip may retain a field click.
    if following == "click" and followup and isinstance(result, UnchangedTabWindow) and str(result) == str(observed):
        return False
    return following in ("click", "double_click", "focus")


class TabResult(NamedTuple):
    hwnd: int
    pid: int
    name: str
    in_document: bool
    method: str  # "already" | "select" | "click"
    verified: bool
    point: Optional[tuple[int, int]] = None
    selected_by_state: bool = False


class TabError(ValueError):
    """``str()`` is a fixed worker refusal reason; ``code`` the precise cause; ``matches`` the count."""

    def __init__(self, reason: str, code: str, matches: int = 0):
        super().__init__(reason)
        self.code, self.matches = code, matches


# Model-facing refusal reasons for named-tab clicks (fixed strings, never screen text) and their hints.
TAB_HINTS = {
    "Ambiguous tab": "Several tabs share that name; ask which one, or name it by position (second, last).",
    "Tab not found": "No tab with that name in the focused window; use the tab's visible title.",
    "Tab not confirmed": "The tab was clicked once but did not report selected; check the next screen.",
    "Wrong tab": "One click selected a different tab than the one named; say so, do not report success.",
}
# Raised during resolution, before any input.
TAB_PRE_DISPATCH = frozenset({"Ambiguous tab", "Tab not found"})


# ----- naming -----------------------------------------------------------------------------------

_SEP = r"\s*(?:[-–—|:·•]|\(\d+\))"
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
            "eighth": 8, "ninth": 9, "tenth": 10, "last": -1}
_GENERIC = {"next", "previous", "prev", "other", "this", "current", "active", "that", "same", "right",
            "left", "open", "selected", "another", "new", "empty", "blank", "that one", "this one"}
# "new" only as "new tab": titles such as "New York Times" still name a tab to switch to.
_NON_SWITCH = re.compile(r"\b(?:close|remove|new\s+tabs?|add|mute|unmute|pin|unpin|duplicate|reload|drag|move)\b")
_FILLER = re.compile(r"\b(?:switch|go|change|move|jump|back)\s+to\b|\b(?:click|open|select|choose|pick|"
                     r"activate|show|focus|press|tap)\b(?:\s+on)?|\b(?:the|a|an|browser)\b")


def _with_group(label: str) -> str:
    text = re.sub(r"\s+", " ", str(label or "")).strip().casefold()
    # Chrome appends accessibility-only status to a tab's displayed title.
    # Use the same name for ordinal counting, resolution and selection proof.
    return without_tab_status(text).strip()


def norm(label: str) -> str:
    return GROUP_SUFFIX.sub("", _with_group(label)).strip()


def spoken_switch_title(spoken: str) -> Optional[str]:
    """Extract an initial switch without treating the next instruction as a title."""
    spoken = spoken.strip().casefold()
    spoken = re.split(r"(?<=\btab)(?:[.!?]\s+|[,;]\s*|\s+(?:and|then)\s+)|"
                      r"[.!?,;]\s+(?=(?:(?:and|then)\s+)*(?:set|fill|type|enter|click|select|change|put|update|save)\b)",
                      spoken, maxsplit=1)[0]
    # A request to read the destination isn't part of its name. Don't split
    # arbitrary conjunctions: they may be part of a title or a second action.
    spoken = re.split(r"(?:[.!?]\s+|,?\s+and\s+)(?:tell me|read me|what['’]s|what is|what do you see)\b",
                      spoken, maxsplit=1)[0]
    match = re.fullmatch(r"(?:(?:actually|no|please|okay|now)[., ]+)*(?:switch|go|jump) to "
                         r"(?:the )?(.+?)(?: tab)?(?: instead)?[.!?]*", spoken)
    return match[1] if match else None


def grouped_request(text: str) -> Optional[tuple[str, int]]:
    # Keep the group literal: "First Team" isn't an ordinal for the tab.
    m = re.fullmatch(r"(.+?) tab in (?:the )?(.+?) (?:tab )?group", text)
    if m and not _NON_SWITCH.search(m[1]):
        title = re.sub(r"^(?:click |select |switch to |go to )?(?:the )?", "", m[1])
        if title:
            return f"{title} - part of group {m[2]}", 0
    return None


def tab_request(target: str) -> Optional[tuple[str, int]]:
    """``(title, ordinal)`` when ``target`` asks to switch to a named tab, else None.

    ``ordinal`` is 0 when none was said, -1 for "last". Generic "tab" with no title is None.
    """
    text = _with_group(target).strip(" .!?\"'")
    if not re.search(r"\btabs?\b", text) or _NON_SWITCH.search(text):
        return None
    if grouped := grouped_request(text):
        return grouped
    ordinal = 0
    m = re.search(r"\b(" + "|".join(ORDINALS) + r")\b", text)
    if m:
        ordinal, text = ORDINALS[m.group(1)], text[:m.start()] + text[m.end():]
    m = re.search(r"\btabs?\s*(?:#|number\s+|no\.?\s*)?(\d{1,2})\s*$", text)
    if m and not ordinal:
        ordinal, text = int(m.group(1)), text[:m.start()] + " tab"
    text = re.sub(r"\btabs?\b", " ", text)
    text = _FILLER.sub(" ", text)
    title = re.sub(r"\s+", " ", text).strip(" .,:;\"'“”‘’")
    if not re.search(r"\w", title) or title in _GENERIC:
        return None  # "next tab", "this tab": relative moves, not names. One-letter titles ("X") are names.
    return title, ordinal


def _tier(name: str, want: str) -> Optional[int]:
    if name == want:
        return 0
    if re.match(re.escape(want) + _SEP, name):
        return 1
    if len(want) >= 3 and re.search(r"(?<!\w)" + re.escape(want) + r"(?!\w)", name):
        return 2
    return None


def candidates(tabs: Iterable[Tab], title: str) -> list[Tab]:
    """All tabs in the best matching tier (chrome tabs before document tabs), left to right.
    Disabled tabs (hidden in a collapsed group) count, so a hidden twin keeps a name ambiguous."""
    # A named group constrains resolution, but never proves which twin is active.
    qualified = GROUP_SUFFIX.search(_with_group(title))
    want = norm(title)
    if not want:
        return []
    tabs = list(tabs)
    for group in ([t for t in tabs if not t.in_document], [t for t in tabs if t.in_document]):
        if qualified:
            group = [t for t in group if (suffix := GROUP_SUFFIX.search(_with_group(t.name)))
                     and suffix[1] == qualified[1]]
        tiers = [(_tier(norm(t.name), want), t) for t in group]
        best = min((k for k, _ in tiers if k is not None), default=None)
        if best is not None:
            return sorted((t for k, t in tiers if k == best), key=lambda t: (t.hwnd, t.rect[1], t.rect[0]))
    return []


def resolve(tabs: Iterable[Tab], title: str, ordinal: int = 0, scope: str = "auto") -> Tab:
    """The one tab named ``title``. ``scope``: "auto" (chrome first), "strip" or "document" only."""
    tabs = list(tabs)
    if scope == "strip":
        tabs = [t for t in tabs if not t.in_document]
    elif scope == "document":
        tabs = [t for t in tabs if t.in_document]
    found = candidates(tabs, title)
    if not found:
        raise TabError("No window", "no_tab")
    if ordinal:
        if len({t.hwnd for t in found}) > 1:
            raise TabError("Ambiguous window", "ambiguous_tab", len(found))  # ordinals are per window
        if not -len(found) <= (ordinal if ordinal < 0 else ordinal - 1) < len(found):
            raise TabError("No window", "no_tab")
        found = [found[ordinal if ordinal < 0 else ordinal - 1]]
    if len(found) != 1:
        raise TabError("Ambiguous window", "ambiguous_tab", len(found))
    if not found[0].enabled:
        raise TabError("No window", "no_tab")  # disabled or hidden: nothing to select or click
    return found[0]


def safe_point(tab: Tab, margin: int = 4) -> Optional[tuple[int, int]]:
    """A point inside the tab clear of its child buttons: centre of the widest free horizontal span."""
    left, top, right, bottom = tab.rect
    if right - left < 4 or bottom - top < 4:
        return None
    y = (top + bottom) // 2
    spans = [(left + 2, right - 2)]
    for bl, bt, br, bb in tab.blockers:
        if bb <= top or bt >= bottom:
            continue  # a button above/below the tab row does not cover it
        cut = []
        for a, b in spans:
            if br + margin <= a or bl - margin >= b:
                cut.append((a, b))
                continue
            if bl - margin > a:
                cut.append((a, bl - margin))
            if br + margin < b:
                cut.append((br + margin, b))
        spans = cut
    spans = [s for s in spans if s[1] - s[0] >= 6]
    if not spans:
        return None
    a, b = max(spans, key=lambda s: s[1] - s[0])
    return (a + b) // 2, y


# ----- the driver SOM snapshot ------------------------------------------------------------------
def som_tabs(elements: Sequence[Any], hwnd: int, pid: int) -> list[Tab]:
    """Tabs from a flat driver snapshot of one window. No hierarchy or state: all count as chrome tabs
    with unknown selection; Button elements inside a tab's box are its blockers."""
    buttons = [tuple(e.bounds) for e in elements if str(getattr(e, "role", "")).casefold() in ("button", "axbutton")]
    out = []
    for e in elements:
        if str(getattr(e, "role", "")).casefold() not in ("tabitem", "axtab", "page tab", "tab"):
            continue
        epid, ewid = getattr(e, "pid", 0), getattr(e, "window_id", 0)
        if (epid and pid and epid != pid) or (ewid and hwnd and ewid != hwnd):
            continue
        x, y, w, h = e.bounds
        if w <= 0 or h <= 0:
            continue
        rect = (x, y, x + w, y + h)
        inner = tuple((bx, by, bx + bw, by + bh) for bx, by, bw, bh in buttons
                      if bw > 0 and bh > 0 and bw * bh < w * h and x <= bx + bw / 2 < x + w and y <= by + bh / 2 < y + h)
        flag = next((v for k, v in (getattr(e, "attributes", None) or {}).items()
                     if k in ("selected", "is_selected", "SelectionItem.IsSelected") and isinstance(v, bool)), None)
        out.append(Tab(name=str(e.label or ""), key=f"som/{e.index}", strip="som", in_document=False,
                       selected=flag, hwnd=hwnd, pid=pid, rect=rect, blockers=inner, index=int(e.index)))
    return out


# ----- verification -----------------------------------------------------------------------------
def same(a: Tab, b: Tab) -> bool:
    """Same strip, same kind and same title: the only facts that survive a re-read. A bare key is not
    identity (snapshot keys are element indexes and are reused for a different tab)."""
    return a.strip == b.strip and a.in_document == b.in_document and norm(a.name) == norm(b.name)


def twins(tabs: Sequence[Tab], target: Tab) -> list[Tab]:
    """Tabs indistinguishable from ``target`` by title in its window and strip, left to right."""
    return sorted((t for t in tabs if t.hwnd == target.hwnd and same(t, target)),
                  key=lambda t: (t.rect[1], t.rect[0]))


def match(tabs: Sequence[Tab], target: Tab, basis: Optional[Sequence[Tab]] = None) -> list[Tab]:
    """``target`` in a fresh read: ``[tab]`` when its identity is consistent, ``[]`` when it is gone
    or cannot be told apart from a recycled one, several when the title became ambiguous.

    ``basis`` is the read ``target`` came from. A title that was unique there may follow the title
    (keys shift when tabs open or close). A duplicated title is identified by its position among the
    same-titled tabs AND its key; if their number changed, the position no longer names it.
    """
    now = twins(tabs, target)
    if basis is None:
        exact = [t for t in now if t.key == target.key]
        return exact or now
    then = twins(basis, target)
    rank = next((i for i, t in enumerate(then) if t.key == target.key), None)
    if rank is None or not now:
        return []
    if len(now) > len(then):
        return now  # another tab took the same title: ambiguous, never guess
    if len(now) < len(then):
        return []  # one of the same-titled tabs vanished: its position no longer names the target
    if GROUP_SUFFIX.search(target.name) and _with_group(now[rank].name) != _with_group(target.name):
        return []  # a same-title replacement in a different group is not the requested tab
    if len(then) == 1:
        return now  # a unique title is its own identity
    return [now[rank]] if now[rank].key == target.key else []


def state(tabs: Sequence[Tab], target: Tab, basis: Optional[Sequence[Tab]] = None) -> Optional[bool]:
    """True: target selected alone in its strip. False: positively not (or gone, or a sibling is
    positively selected). None: no state exposed and nothing contradicts it."""
    mine = match(tabs, target, basis)
    if len(mine) != 1:
        return False if not mine else None
    others = [t for t in tabs if t.hwnd == target.hwnd and t.strip == target.strip and t is not mine[0]
              and t.selected]
    if mine[0].selected is None:
        return False if others else None
    return bool(mine[0].selected) and not others


def title_names(title: str, name: str) -> int:
    """How a window title names a tab: 2 when the title IS the name or starts with it plus a separator
    (``Inbox - Browser``), 1 for a whole word/phrase inside it, 0 not at all."""
    want, have = norm(name), norm(title)
    if not want:
        return 0
    if have == want or re.match(re.escape(want) + _SEP, have):
        return 2
    return 1 if re.search(r"(?<!\w)" + re.escape(want) + r"(?!\w)", have) else 0


class WindowTitles:
    """``title_says`` over a live window-title getter (``title_of(hwnd)`` -> str, None when gone)."""

    def __init__(self, title_of: Callable[[int], Optional[str]]):
        self.window_title = title_of

    def __call__(self, hwnd: int, name: str) -> int:
        text = self.window_title(hwnd)
        return 0 if text is None else title_names(text, name)


def title_level(title_says: Optional[Callable[[int, str], Any]], tabs: Sequence[Tab], target: Tab) -> int:
    """The window title's naming level for ``target`` when it singles the target out, else 0.

    ``title_says(hwnd, name)`` returns a ``title_names`` level (a bool counts as a loose 1); when it
    has a ``window_title(hwnd)`` attribute the live title is read once per check instead.
    A title that names another tab of the window at least as well does not count (``Google Maps -
    Browser`` is not ``Google``). Titles carry no position: callers must not read a level as
    evidence for one of several same-titled tabs unless the title named none of them before input."""
    if title_says is None:
        return 0
    raw = getattr(title_says, "window_title", None)
    if raw is not None:
        text = raw(target.hwnd)
        if text is None:
            return 0
        says = lambda name: title_names(text, name)
    else:
        says = lambda name: int(title_says(target.hwnd, name) or 0)
    level = says(target.name)
    if not level:
        return 0
    for t in tabs:
        if t.hwnd == target.hwnd and norm(t.name) and norm(t.name) != norm(target.name) and says(t.name) >= level:
            return 0
    return level


_COUNTER = re.compile(r"^\(\d+\)\s*")


def title_is(title: str, name: str) -> bool:
    """Strict: the window title IS this tab's title (``Name`` or ``Name - App``), so a tab whose title
    merely contains another tab's title (``Report`` inside ``Report copy - App``) never counts."""
    want, have = _COUNTER.sub("", norm(name)), _COUNTER.sub("", norm(title))
    return bool(want) and (have == want or bool(re.match(re.escape(want) + _SEP, have)))


def title_tabs(title: str, tabs: Sequence[Tab]) -> list[Tab]:
    """The tabs a window title strictly names; among nested names the longest wins."""
    named = [t for t in tabs if title_is(title, t.name)]
    longest = max((len(norm(t.name)) for t in named), default=0)
    return [t for t in named if len(norm(t.name)) == longest]


def clear_point(tab: Tab, tabs: Sequence[Tab], margin: int = 4) -> Optional[tuple[int, int]]:
    """``safe_point`` that also keeps clear of neighbouring tabs of the same strip: tab boxes overlap
    (the neighbour that is drawn on top receives a click in the overlap)."""
    others = tuple(t.rect for t in tabs if t is not tab and t.strip == tab.strip and t.hwnd == tab.hwnd
                   and t.rect[0] < tab.rect[2] and tab.rect[0] < t.rect[2]
                   and t.rect[1] < tab.rect[3] and tab.rect[1] < t.rect[3])
    return safe_point(tab._replace(blockers=tab.blockers + others), margin)


# ----- selection --------------------------------------------------------------------------------
def select_tab(title: str, windows: Sequence[dict[str, Any]], reader: Any, *, guard: Callable[[], None],
               mark: Callable[[], None], activate: Callable[[dict[str, Any]], int],
               click: Optional[Callable[[int, int], None]] = None,
               title_says: Optional[Callable[[int, str], bool]] = None,
               ordinal: int = 0, scope: str = "auto", timeout: float = 1.0,
               pinned: Optional[Tab] = None, ready: Optional[Callable[[Tab], None]] = None,
               basis: Optional[Sequence[Tab]] = None) -> TabResult:
    """Select the one tab named ``title`` among ``windows`` (dicts with ``window_id``/``pid``).

    ``guard`` re-checks Stop between reads; ``mark`` is the stop gate right before input; ``activate``
    brings a window forward (and verifies it); ``click(x, y)`` is the optional physical fallback
    when the tab exposes no selection pattern. ``pinned`` skips name resolution (the caller already
    resolved one tab from the read ``basis``); ``ready(tab)`` re-checks focus right before input.
    The target is re-identified after activation and refused when its identity is no longer
    consistent (vanished, recycled key, changed count of same-titled tabs). A window title is
    evidence only when it singles the target out and did so only after the input.
    Raises TabError / ValueError; never retries input.
    """
    windows = [w for w in windows if w.get("window_id") and w.get("pid")][:8]

    def read(documents):
        found = []
        for w in windows:
            guard()
            found += reader.tabs(int(w["window_id"]), int(w["pid"]), documents=documents)
        return found

    if pinned is not None:
        target = pinned
    else:
        found = [] if scope == "document" else read(False)
        if scope != "strip" and not candidates(found, title):
            found = read(True)
        target = resolve(found, title, ordinal, scope)
        basis = found
    row = next(w for w in windows if int(w["window_id"]) == target.hwnd and int(w["pid"]) == target.pid)
    wid = activate(row)
    if wid != target.hwnd:
        raise ValueError("Focus unavailable")
    guard()
    fresh = reader.tabs(target.hwnd, target.pid, documents=target.in_document)
    now = match(fresh, target, basis)
    if len(now) != 1 or not now[0].enabled:
        raise TabError("Target changed", "target_changed")
    target = now[0]

    def armed():
        # Final gate, immediately before input: Stop/epoch, the exact foreground window, then mark.
        guard()
        if ready is not None:
            ready(target)
        mark()

    known = state(fresh, target, fresh)
    before = title_level(title_says, fresh, target) if known is not True else 0
    if known is True or (known is None and before == 2 and len(twins(fresh, target)) == 1):
        # Positive state, or (no state exposed) a title that IS this tab's and no other's.
        guard()  # a Stop or focus change during the read must not report success
        if ready is not None:
            ready(target)
        return TabResult(target.hwnd, target.pid, target.name, target.in_document, "already", True, selected_by_state=known is True)
    # A gated reader (UI Automation) runs ``armed`` itself, after its element lookup and identity
    # re-check, right before the COM action: the lookup can walk thousands of nodes.
    gated = bool(getattr(reader, "gated", False))
    if not gated:
        armed()
    point = None
    if reader.select(target, before=armed) if gated else reader.select(target):
        method = "select"
    elif click is not None:
        point = safe_point(target)
        if point is None:
            raise TabError("Ambiguous target", "no_safe_point")
        if gated:
            armed()
        click(*point)
        method = "click"
    else:
        raise TabError("Focus unavailable", "no_select_route")
    if not verify(reader, target, guard, title_says, timeout, basis=fresh, before=before):
        raise TabError("Focus unavailable", "not_selected")
    return TabResult(target.hwnd, target.pid, target.name, target.in_document, method, True, point)


def verify(reader: Any, target: Tab, guard: Callable[[], None],
           title_says: Optional[Callable[[int, str], Any]], timeout: float,
           basis: Optional[Sequence[Tab]] = None, before: int = 0) -> bool:
    """Poll for evidence that ``target`` (identified against ``basis``, the pre-input read) is now
    selected. Per-target state wins; a positively selected sibling contradicts. With no state, the
    window title must single the target out more strongly than it did before the input (``before``):
    an unchanged title is no evidence that the input did anything."""
    end = time.monotonic() + timeout
    # Several same-titled tabs: the title can only show that the input moved selection onto that
    # title from elsewhere, never which of them; a title already naming them proves nothing.
    if basis is not None and len(twins(basis, target)) > 1:
        title_says = None
    while True:
        guard()
        try:
            seen_tabs = reader.tabs(target.hwnd, target.pid, documents=target.in_document)
            seen = state(seen_tabs, target, basis)
        except (OSError, ValueError, RuntimeError):
            seen_tabs, seen = list(basis or ()), None
        if seen is True:
            return True
        if seen is None and title_level(title_says, seen_tabs or list(basis or ()), target) > before:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.06)


# ----- Windows UI Automation (ctypes, no comtypes dependency) -----------------------------------
_CT_BUTTON, _CT_TAB, _CT_TABITEM, _CT_DOCUMENT = 50000, 50018, 50019, 50030
_PROP_PROCESS_ID, _PROP_CONTROLTYPE, _PROP_SELECTED, _PROP_LEGACY_STATE = 30002, 30003, 30079, 30096
_PAT_SELECTIONITEM, _PAT_LEGACY = 10010, 10018
_STATE_SELECTED, _STATE_SELECTABLE = 0x2, 0x200000
_VT_I4, _VT_BOOL = 3, 11
_TREESCOPE_DESCENDANTS = 4
_CLSID_CUIAUTOMATION = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
_IID_IUIAUTOMATION = "{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}"
_IID_SELECTIONITEM = "{a8efa66a-0fda-421a-9194-38021f3578ea}"
_IID_LEGACY = "{828055ad-355b-4435-86d5-3b51c14a9b1b}"
# vtable slots (IUnknown takes 0-2)
_UIA_ELEMENT_FROM_HANDLE, _UIA_CONTROL_WALKER, _UIA_PROPERTY_CONDITION = 6, 14, 23
_EL_RUNTIME_ID, _EL_FIND_ALL, _EL_PROPERTY, _EL_PATTERN_AS = 4, 6, 10, 14
_EL_CONTROL_TYPE, _EL_NAME, _EL_ENABLED, _EL_RECT = 21, 23, 28, 43
_ARR_LENGTH, _ARR_GET = 3, 4
_WALK_PARENT, _WALK_FIRST_CHILD, _WALK_NEXT = 3, 4, 6
_SEL_SELECT, _LEGACY_DEFAULT_ACTION = 3, 4


class UiaReader:
    """Tabs of one top-level window through IUIAutomation. Physical-pixel rects (PMv2 thread context)."""

    NODE_BUDGET, DEPTH, DOC_TABS = 4000, 30, 200
    gated = True  # ``select(target, before=...)`` runs ``before`` right before the COM action

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as wt

        self.c, self.wt = c, wt
        self.ole32, self.oleaut = c.OleDLL("ole32"), c.WinDLL("oleaut32")
        self.oleaut.SysFreeString.argtypes = [c.c_void_p]
        self.oleaut.VariantClear.argtypes = [c.c_void_p]
        for fn in ("SafeArrayGetLBound", "SafeArrayGetUBound"):
            getattr(self.oleaut, fn).argtypes = [c.c_void_p, c.c_uint, c.POINTER(c.c_long)]
        self.oleaut.SafeArrayGetElement.argtypes = [c.c_void_p, c.POINTER(c.c_long), c.c_void_p]
        self.oleaut.SafeArrayDestroy.argtypes = [c.c_void_p]

        class VARIANT(c.Structure):
            _fields_ = [("vt", c.c_ushort), ("r1", c.c_ushort), ("r2", c.c_ushort), ("r3", c.c_ushort),
                        ("val", c.c_longlong), ("pad", c.c_void_p)]

        self.VARIANT = VARIANT
        self.local = threading.local()

    # -- COM plumbing --
    def guid(self, text):
        g = (self.c.c_byte * 16)()
        self.ole32.CLSIDFromString(self.c.c_wchar_p(text), g)
        return g

    def call(self, ptr, slot, *args, argtypes=()):
        c = self.c
        vtbl = c.cast(c.c_void_p.from_address(ptr).value, c.POINTER(c.c_void_p))
        fn = c.WINFUNCTYPE(c.HRESULT, c.c_void_p, *argtypes)(vtbl[slot])
        return fn(ptr, *args)

    def release(self, ptr):
        if ptr:
            c = self.c
            vtbl = c.cast(c.c_void_p.from_address(ptr).value, c.POINTER(c.c_void_p))
            c.WINFUNCTYPE(c.c_ulong, c.c_void_p)(vtbl[2])(ptr)

    def out_ptr(self, ptr, slot, *args, argtypes=()):
        c = self.c
        out = c.c_void_p()
        self.call(ptr, slot, *args, c.byref(out), argtypes=(*argtypes, c.POINTER(c.c_void_p)))
        return out.value

    def uia(self):
        cached = getattr(self.local, "uia", None)
        if cached:
            return cached
        try:
            self.ole32.CoInitializeEx(None, 0)  # MTA; an STA thread reports RPC_E_CHANGED_MODE and is fine
        except OSError:
            pass
        c = self.c
        out = c.c_void_p()
        self.ole32.CoCreateInstance(self.guid(_CLSID_CUIAUTOMATION), None, 1 | 4,
                                    self.guid(_IID_IUIAUTOMATION), c.byref(out))
        self.local.uia = out.value
        self.local.walker = self.out_ptr(out.value, _UIA_CONTROL_WALKER)
        return out.value

    # -- element reads --
    def int_prop(self, el, slot):
        v = self.c.c_int()
        self.call(el, slot, self.c.byref(v), argtypes=(self.c.POINTER(self.c.c_int),))
        return v.value

    def name(self, el):
        c = self.c
        b = c.c_void_p()
        self.call(el, _EL_NAME, c.byref(b), argtypes=(c.POINTER(c.c_void_p),))
        try:
            return c.wstring_at(b.value) if b.value else ""
        finally:
            self.oleaut.SysFreeString(b)

    def rect(self, el):
        r = self.wt.RECT()
        self.call(el, _EL_RECT, self.c.byref(r), argtypes=(self.c.POINTER(self.wt.RECT),))
        return int(r.left), int(r.top), int(r.right), int(r.bottom)

    def variant(self, el, prop):
        v = self.VARIANT()
        self.call(el, _EL_PROPERTY, prop, self.c.byref(v), argtypes=(self.c.c_int, self.c.POINTER(self.VARIANT)))
        try:
            if v.vt == _VT_BOOL:
                return bool(v.val & 0xFFFF)
            if v.vt == _VT_I4:
                return int(self.c.c_int32(v.val & 0xFFFFFFFF).value)
            return None
        finally:
            self.oleaut.VariantClear(self.c.byref(v))

    def selected(self, el):
        value = self.variant(el, _PROP_SELECTED)
        if isinstance(value, bool):
            return value
        legacy = self.variant(el, _PROP_LEGACY_STATE)
        if isinstance(legacy, int) and legacy & _STATE_SELECTABLE:
            return bool(legacy & _STATE_SELECTED)
        return None

    def runtime_id(self, el):
        c = self.c
        arr = c.c_void_p()
        self.call(el, _EL_RUNTIME_ID, c.byref(arr), argtypes=(c.POINTER(c.c_void_p),))
        if not arr.value:
            return ""
        try:
            lo, hi = c.c_long(), c.c_long()
            self.oleaut.SafeArrayGetLBound(arr, 1, c.byref(lo))
            self.oleaut.SafeArrayGetUBound(arr, 1, c.byref(hi))
            parts = []
            for i in range(lo.value, hi.value + 1):
                item, idx = c.c_int(), c.c_long(i)
                self.oleaut.SafeArrayGetElement(arr, c.byref(idx), c.byref(item))
                parts.append(str(item.value))
            return ".".join(parts)
        finally:
            self.oleaut.SafeArrayDestroy(arr)

    def children(self, el):
        walker = self.local.walker
        child = self.out_ptr(walker, _WALK_FIRST_CHILD, el, argtypes=(self.c.c_void_p,))
        while child:
            yield child
            child = self.out_ptr(walker, _WALK_NEXT, child, argtypes=(self.c.c_void_p,))

    def button_rects(self, el):
        rects = []
        for child in list(self.children(el)):
            try:
                if self.int_prop(child, _EL_CONTROL_TYPE) == _CT_BUTTON:
                    rects.append(self.rect(child))
            finally:
                self.release(child)
        return tuple(rects)

    def tab(self, el, hwnd, pid, strip, in_document):
        return Tab(name=self.name(el), key=self.runtime_id(el) or f"{strip}/{self.name(el)}", strip=strip,
                   in_document=in_document, selected=self.selected(el), hwnd=hwnd, pid=pid, rect=self.rect(el),
                   blockers=self.button_rects(el), enabled=bool(self.int_prop(el, _EL_ENABLED)))

    def strip_of(self, el):
        """Runtime id of the nearest Tab container above ``el`` (a few hops), else ""."""
        walker, node, owned = self.local.walker, el, []
        try:
            for _ in range(6):
                node = self.out_ptr(walker, _WALK_PARENT, node, argtypes=(self.c.c_void_p,))
                if not node:
                    return ""
                owned.append(node)
                if self.int_prop(node, _EL_CONTROL_TYPE) == _CT_TAB:
                    return self.runtime_id(node)
            return ""
        finally:
            for p in owned:
                self.release(p)

    # -- public reader protocol --
    def tabs(self, hwnd: int, pid: int, documents: bool = False) -> list[Tab]:
        return self._physical(lambda: self._tabs(hwnd, pid, documents))

    def _physical(self, fn):
        from .windwalker_win32 import _physical, _user32

        return _physical(_user32(), fn)

    def _tabs(self, hwnd, pid, documents):
        uia = self.uia()
        root = self.out_ptr(uia, _UIA_ELEMENT_FROM_HANDLE, self.c.c_void_p(hwnd), argtypes=(self.c.c_void_p,))
        if not root:
            return []
        out, docs, budget = [], [], [self.NODE_BUDGET]
        try:
            self._walk(root, hwnd, pid, "", 0, out, docs, budget)
            if documents:
                for doc in docs:
                    out += self._doc_tabs(uia, doc, hwnd, pid)
        finally:
            for d in docs:
                self.release(d)
            self.release(root)
        return [t for t in out if t.in_document == documents]

    def _walk(self, el, hwnd, pid, strip, depth, out, docs, budget):
        for child in list(self.children(el)):
            budget[0] -= 1
            keep = False
            try:
                if budget[0] < 0:
                    continue
                ct = self.int_prop(child, _EL_CONTROL_TYPE)
                if ct == _CT_DOCUMENT:
                    docs.append(child)  # page content: read later only if the chrome has no match
                    keep = True
                elif ct == _CT_TABITEM:
                    out.append(self.tab(child, hwnd, pid, strip or "window", False))
                elif depth < self.DEPTH:
                    self._walk(child, hwnd, pid, self.runtime_id(child) if ct == _CT_TAB else strip,
                               depth + 1, out, docs, budget)
            finally:
                if not keep:
                    self.release(child)

    def _doc_tabs(self, uia, doc, hwnd, pid):
        c = self.c
        v = self.VARIANT()
        v.vt, v.val = _VT_I4, _CT_TABITEM
        cond = self.out_ptr(uia, _UIA_PROPERTY_CONDITION, _PROP_CONTROLTYPE, v, argtypes=(c.c_int, self.VARIANT))
        arr = self.out_ptr(doc, _EL_FIND_ALL, _TREESCOPE_DESCENDANTS, c.c_void_p(cond),
                           argtypes=(c.c_int, c.c_void_p))
        out = []
        try:
            n = c.c_int()
            if arr:
                self.call(arr, _ARR_LENGTH, c.byref(n), argtypes=(c.POINTER(c.c_int),))
            for i in range(min(n.value, self.DOC_TABS)):
                el = self.out_ptr(arr, _ARR_GET, i, argtypes=(c.c_int,))
                try:
                    out.append(self.tab(el, hwnd, pid, "doc:" + (self.strip_of(el) or "page"), True))
                finally:
                    self.release(el)
        finally:
            self.release(arr)
            self.release(cond)
        return out

    def select(self, target: Tab, before: Optional[Callable[[], None]] = None) -> bool:
        """SelectionItem.Select, else LegacyIAccessible default action. False: no non-pointer route.

        ``before`` (Stop/epoch/focus gate + mark) runs after the element lookup and identity
        re-check, immediately before the COM action; it raises to refuse with nothing sent.
        """
        return self._physical(lambda: self._select(target, before))

    def _find(self, target):
        """Re-find the element for ``target`` by runtime id (never by position)."""
        uia = self.uia()
        root = self.out_ptr(uia, _UIA_ELEMENT_FROM_HANDLE, self.c.c_void_p(target.hwnd), argtypes=(self.c.c_void_p,))
        if not root:
            return None
        hits: list[int] = []
        try:
            self._collect(root, target, hits, [self.NODE_BUDGET], 0)
        finally:
            self.release(root)
        if len(hits) != 1:
            for h in hits:
                self.release(h)
            return None
        return hits[0]

    def _collect(self, el, target, hits, budget, depth):
        for child in list(self.children(el)):
            budget[0] -= 1
            keep = False
            try:
                if budget[0] < 0:
                    continue
                ct = self.int_prop(child, _EL_CONTROL_TYPE)
                if ct == _CT_TABITEM:
                    if self.runtime_id(child) == target.key:
                        hits.append(child)
                        keep = True
                elif depth < self.DEPTH and (ct != _CT_DOCUMENT or target.in_document):
                    self._collect(child, target, hits, budget, depth + 1)
            finally:
                if not keep:
                    self.release(child)

    def same_element(self, el, target):
        """The found node is still ``target``: runtime id, name, owning process, enabled."""
        return (self.runtime_id(el) == target.key and self.name(el) == target.name
                and self.variant(el, _PROP_PROCESS_ID) == target.pid and bool(self.int_prop(el, _EL_ENABLED)))

    def _select(self, target, before=None):
        el = self._find(target)
        if not el:
            raise TabError("Target changed", "target_changed")
        try:
            if not self.same_element(el, target):
                raise TabError("Target changed", "target_changed")
            pattern = self.out_ptr(el, _EL_PATTERN_AS, _PAT_SELECTIONITEM, self.guid(_IID_SELECTIONITEM),
                                   argtypes=(self.c.c_int, self.c.c_void_p))
            if pattern:
                try:
                    if before is not None:
                        before()
                    self.call(pattern, _SEL_SELECT)
                    return True
                finally:
                    self.release(pattern)
            legacy = self.out_ptr(el, _EL_PATTERN_AS, _PAT_LEGACY, self.guid(_IID_LEGACY),
                                  argtypes=(self.c.c_int, self.c.c_void_p))
            if legacy:
                try:
                    if before is not None:
                        before()
                    self.call(legacy, _LEGACY_DEFAULT_ACTION)
                    return True
                finally:
                    self.release(legacy)
            return False
        finally:
            self.release(el)


_READER: list[Any] = []


def uia_reader() -> Optional[UiaReader]:
    """Process-wide UIA reader on Windows; None elsewhere or when UI Automation cannot start."""
    if sys.platform != "win32":
        return None
    if not _READER:
        try:
            _READER.append(UiaReader())
        except (OSError, AttributeError, ValueError):
            _READER.append(None)
    return _READER[0]

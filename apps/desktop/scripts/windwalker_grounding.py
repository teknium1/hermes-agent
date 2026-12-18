"""Accessibility grounding: exact control positions from the OS tree, sent as compact text.

Live video carries a few hundred image tokens per frame, so small targets are
guessed. The focused window's accessibility tree names every control with its
exact rectangle. Each action result lists them with short ids; a click step
can name an id instead of estimating pixels, and is re-resolved against the
live tree immediately before input.
"""

import re
from dataclasses import dataclass

CONTROL_ROLES = frozenset({
    "button", "push button", "splitbutton", "tabitem", "page tab", "tab", "hyperlink", "link",
    "menuitem", "menu item", "checkbox", "check box", "radiobutton", "radio button", "edit",
    "searchbox", "textbox", "text field", "entry", "combobox", "combo box", "listitem", "list item",
    "treeitem", "tree item", "dataitem", "slider", "spinner", "axbutton", "axlink", "axtextfield",
    "axcheckbox", "axradiobutton", "axmenuitem", "axpopupbutton", "axcombobox", "axtab", "axcell",
})
SHORT_ROLES = {
    "push button": "button", "splitbutton": "button", "axbutton": "button", "axpopupbutton": "button",
    "tabitem": "tab", "page tab": "tab", "axtab": "tab", "hyperlink": "link", "axlink": "link",
    "menuitem": "menu", "menu item": "menu", "axmenuitem": "menu", "check box": "checkbox",
    "axcheckbox": "checkbox", "radiobutton": "radio", "radio button": "radio", "axradiobutton": "radio",
    "edit": "field", "searchbox": "field", "textbox": "field", "text field": "field", "entry": "field",
    "axtextfield": "field", "combobox": "combo", "combo box": "combo", "axcombobox": "combo",
    "listitem": "item", "list item": "item", "treeitem": "item", "tree item": "item", "dataitem": "item",
    "axcell": "item",
}
ROLE_WORDS = re.compile(
    r"\b(?:the|a|an|button|btn|link|tab|field|box|input|icon|menu|item|option|checkbox|toggle|entry)\b",
    re.IGNORECASE,
)
CONTROLS_LIMIT = 90
LABEL_CHARS = 48


@dataclass(frozen=True)
class Control:
    id: int
    role: str
    label: str
    bounds: tuple  # native x, y, w, h
    center: tuple  # 0-1000 of the shared frame

    def text(self):
        return f'{self.id} {self.role} "{self.label}" @{self.center[0]},{self.center[1]}'


def norm(text):
    return " ".join(re.sub(r"[^\w]+", " ", str(text or "").casefold()).split())


def bare_target(target):
    """A model's target description without role words: 'the Save Draft button' -> 'save draft'."""
    return " ".join(ROLE_WORDS.sub(" ", norm(target)).split())


def frame_coord(lo, length, total):
    """0-1000 frame coordinate whose native pixel (``k * total // 1000``) lands inside
    ``[lo, lo + length)``, nearest the centre; None when no grid point reaches it."""
    centre = lo + length / 2
    k0 = round(centre * 1000 / total)
    for k in sorted(range(k0 - 3, k0 + 4), key=lambda k: (abs(k - k0), k)):
        if 0 <= k <= 1000 and lo <= min(total - 1, k * total // 1000) < lo + length:
            return k
    return None


def label_text(label):
    """The listed form of a label: whitespace collapsed, cut to LABEL_CHARS."""
    return " ".join(str(label or "").split())[:LABEL_CHARS]


def control_rows(elements, wid, pid, size, limit=CONTROLS_LIMIT, ids=None):
    """Labelled interactive controls of one window, visible in the shared frame, top to bottom.

    *ids* (a dict kept across reads) gives the same control the same id in every list, so an
    id from an older list never names a different control. Twins sharing a key in one read get
    distinct ids. A control too small for any 0-1000 frame point to land on is not listed."""
    if not size or not size[0] or not size[1]:
        return []
    W, H = size
    seen, rows = set(), []
    for e in elements or ():
        role = str(getattr(e, "role", "")).casefold()
        label = " ".join(str(getattr(e, "label", "") or "").split())
        x, y, w, h = getattr(e, "bounds", (0, 0, 0, 0))
        if role not in CONTROL_ROLES or not label or w <= 2 or h <= 2:
            continue
        if (getattr(e, "window_id", 0) and wid and e.window_id != wid) or (getattr(e, "pid", 0) and pid and e.pid != pid):
            continue
        cx, cy = x + w // 2, y + h // 2
        if not (0 <= cx < W and 0 <= cy < H):
            continue
        key = (role, label, cx // 4, cy // 4)
        if key in seen:
            continue
        seen.add(key)
        fx, fy = frame_coord(x, w, W), frame_coord(y, h, H)
        if fx is None or fy is None:
            continue
        rows.append((cy, cx, SHORT_ROLES.get(role, role), label[:LABEL_CHARS], (x, y, w, h), (fx, fy)))
    rows.sort(key=lambda r: (r[0] // max(1, H // 100), r[1]))
    out, used = [], set()
    for i, r in enumerate(rows[:limit]):
        if ids is None:
            ident = i + 1
        else:
            key, n = (wid, r[2], r[3], r[1] // 40, r[0] // 40), 0
            while (ident := ids.setdefault(key + ((n,) if n else ()), len(ids) + 1)) in used:
                n += 1
        used.add(ident)
        out.append(Control(ident, r[2], r[3], r[4], r[5]))
    return out


def _within(short, long):
    """Every word of *short*, in order and contiguous, inside *long* (whole words only)."""
    a, b = short.split(), long.split()
    return any(b[i:i + len(a)] == a for i in range(len(b) - len(a) + 1))


def target_matches(target, label):
    """A click's own target text, when given, must name the listed control (whole words)."""
    want, have = bare_target(target), bare_target(label) or norm(label)
    return not want or _within(want, have) or _within(have, want)


def format_controls(rows):
    return "; ".join(r.text() for r in rows)


def same_control(control, elements, size):
    """The live element for a listed control: same role and listed label. One such element may have
    moved (reflow, scroll); among twins only the one at the listed place counts, never a neighbour."""
    if isinstance(control, dict):
        control = Control(0, control["role"], control["label"], tuple(control["bounds"]), (0, 0))
    want = norm(label_text(control.label))
    lx, ly, lw, lh = control.bounds
    cx, cy = lx + lw / 2, ly + lh / 2
    found = []
    for e in elements or ():
        role = SHORT_ROLES.get(str(getattr(e, "role", "")).casefold(), str(getattr(e, "role", "")).casefold())
        if role != control.role or norm(label_text(getattr(e, "label", ""))) != want:
            continue
        x, y, w, h = e.bounds
        if w > 0 and h > 0:
            found.append(e)
    if len(found) == 1:
        x, y, w, h = found[0].bounds
        return found[0] if abs(x + w / 2 - cx) + abs(y + h / 2 - cy) <= max(size) * 0.25 else None
    exact = [e for e in found if tuple(e.bounds) == tuple(control.bounds)]
    if len(exact) == 1:
        return exact[0]
    under = [e for e in found if e.bounds[0] <= cx < e.bounds[0] + e.bounds[2] and e.bounds[1] <= cy < e.bounds[1] + e.bounds[3]]
    return under[0] if len(under) == 1 else None


def clear_point(control, elements):
    """A point inside *control* clear of the smaller controls nested in it (a tab's Close button, a
    row's checkbox): its centre when free, else the middle of its widest free span; None if none."""
    from .windwalker_tabs import safe_point

    x, y, w, h = control.bounds
    blockers = []
    for e in elements or ():
        if e is control or str(getattr(e, "role", "")).casefold() not in CONTROL_ROLES:
            continue
        bx, by, bw, bh = e.bounds
        if 0 < bw * bh < w * h and x <= bx + bw / 2 < x + w and y <= by + bh / 2 < y + h:
            blockers.append((bx, by, bx + bw, by + bh))
    cx, cy = x + w // 2, y + h // 2
    if not any(l <= cx < r and t <= cy < b for l, t, r, b in blockers):
        return cx, cy
    from types import SimpleNamespace

    return safe_point(SimpleNamespace(rect=(x, y, x + w, y + h), blockers=tuple(blockers)))


def named_control(target, elements, x, y, size, reach=0.5):
    """The one control whose label is exactly the model's target, near its point; else None."""
    want = bare_target(target)
    if len(want) < 2 or not size:
        return None
    named, other = [], False
    for e in elements or ():
        role = str(getattr(e, "role", "")).casefold()
        if role not in CONTROL_ROLES or SHORT_ROLES.get(role) == "tab":
            continue  # tabs are resolved by the tab-strip rules
        ex, ey, ew, eh = e.bounds
        if ew > 0 and eh > 0 and ex <= x < ex + ew and ey <= y < ey + eh and not (
                norm(getattr(e, "label", "")) in (want,) or bare_target(getattr(e, "label", "")) == want):
            other = True
        label = norm(getattr(e, "label", ""))
        if label != want and bare_target(label) != want:
            continue
        ex, ey, ew, eh = e.bounds
        if ew <= 0 or eh <= 0:
            continue
        gap = max(ex - x, x - ex - ew, ey - y, y - ey - eh, 0)
        named.append((gap, e))
    inside = [e for gap, e in named if gap == 0]
    if other and not inside:
        return None  # the point is on a different control: never move it onto another
    if len(inside) == 1:
        return inside[0]
    if inside:
        return None  # several equally named controls under the point: keep the model's own point
    near = sorted((gap, i, e) for i, (gap, e) in enumerate(named) if gap <= max(size) * reach)
    if len(near) == 1 or (len(near) > 1 and near[0][0] * 2 < near[1][0]):
        return near[0][2]
    return None
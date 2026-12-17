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


def control_rows(elements, wid, pid, size, limit=CONTROLS_LIMIT, ids=None):
    """Labelled interactive controls of one window, visible in the shared frame, top to bottom.

    *ids* (a dict kept across reads) gives the same control the same id in every list, so an
    id from an older list never names a different control."""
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
        rows.append((cy, cx, SHORT_ROLES.get(role, role), label[:LABEL_CHARS], (x, y, w, h),
                     (round(cx * 1000 / W), round(cy * 1000 / H))))
    rows.sort(key=lambda r: (r[0] // max(1, H // 100), r[1]))
    out = []
    for i, r in enumerate(rows[:limit]):
        if ids is None:
            ident = i + 1
        else:
            key = (wid, r[2], r[3], r[1] // 40, r[0] // 40)
            ident = ids.setdefault(key, len(ids) + 1)
        out.append(Control(ident, r[2], r[3], r[4], r[5]))
    return out


def target_matches(target, label):
    """A click's own target text, when given, must name the listed control."""
    want, have = bare_target(target), bare_target(label) or norm(label)
    return not want or want in have or have in want


def format_controls(rows):
    return "; ".join(r.text() for r in rows)


def same_control(control, elements, size):
    """The live element for a listed control: same role and label, nearest its listed rectangle."""
    if isinstance(control, dict):
        control = Control(0, control["role"], control["label"], tuple(control["bounds"]), (0, 0))
    want = norm(control.label)
    best = None
    for e in elements or ():
        role = SHORT_ROLES.get(str(getattr(e, "role", "")).casefold(), str(getattr(e, "role", "")).casefold())
        if role != control.role or norm(getattr(e, "label", ""))[:LABEL_CHARS] != want[:LABEL_CHARS]:
            continue
        x, y, w, h = e.bounds
        if w <= 0 or h <= 0:
            continue
        d = abs(x + w / 2 - control.bounds[0] - control.bounds[2] / 2) + abs(y + h / 2 - control.bounds[1] - control.bounds[3] / 2)
        if best is None or d < best[0]:
            best = (d, e)
    if best is None or best[0] > max(size) * 0.25:
        return None
    return best[1]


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
"""Full-desktop sensing and input for the Windwalker worker (private X11 seat only).

`DesktopScreen` is a mixin for `windwalker.Session`. It never imports the worker
module at import time: runtime helpers (xd, log, emit, ops, keys) come from
``self.runtime`` when injected (tests), otherwise ``from . import windwalker``
inside the call. Every refusal raises ValueError; nothing relies on ``assert``.

Host contract (attributes the Session provides): self.lock (asyncio.Lock),
self.b (cua driver), self.paused, self.epoch, self.stop, self.recent,
self.active, self.expected, self.frame, self.live, self.send(), self.pause().
"""

import asyncio as a
import base64
import io
import json
import os
import re
import subprocess as sp
import sys
import time
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageChops

from .windwalker_intent import direct_mode
from .windwalker_tabs import SelectedTabWindow

LABEL_W, LABEL_H, LABEL_TTL = 352, 172, 20.0
FRAME_MAX_AGE = 3.0
SENSITIVE = re.compile(
    r"password|passphrase|polkit|authenticat|keyring|pinentry|sudo(?:edit|ers|askpass)?(?![a-z])|askpass|gcr-prompter|unlock|credential|1password|bitwarden|keepass|dashlane|lastpass|one-time code|2fa|keychain",
    re.IGNORECASE,
)
PROTECTED = re.compile(
    r"terminal|xterm|konsole|alacritty|kitty|tilix|terminator|urxvt|wezterm|ghostty|ptyxis|org\.gnome\.console|xfce4-terminal|foot\b",
    re.IGNORECASE,
)
# Controls that execute what is typed into them, embedded in otherwise ordinary apps (IDE terminal
# panels, debug consoles, notebook shells). Matched on accessibility role + label, never on content.
TERMINAL_CONTROL = re.compile(
    r"\bterminal\b|\bxterm\b|\bconsole\b|\bpowershell\b|\bshell\b|\bbash\b|\bzsh\b|\bcmd\.exe\b",
    re.IGNORECASE,
)
TEXT_INPUT_ROLE = re.compile(
    r"^(?:axtextarea|axtextfield|text ?area|text ?field|edit|entry|text|document|textbox)$",
    re.IGNORECASE,
)
# Spreadsheet/formula injection: a leading sign followed by a function call, DDE pipe or sheet ref.
FORMULA = re.compile(r"[A-Za-z_][\w.]*\s*\(|\||![$A-Za-z]|^\S*:\S*!")


def typing_timeout(text):
    return 10.0 + min(4096, len(text)) / 100


TYPE_DRAIN_RESERVE_S = 5.0  # focus verification and worker scheduling
TYPE_QUIET_S = 0.1  # a ping answered this fast means the target is no longer backlogged
AX_MISS_TTL_S = 10.0  # do not re-ask the driver for a window it just could not resolve


def x11_ping(wid, timeout, check):
    # Xlib error handlers are process-wide; isolate BadWindow and hung X servers.
    probe = os.path.join(os.path.dirname(__file__), "windwalker_ping.py")
    deadline = time.monotonic() + timeout
    check()
    with sp.Popen([sys.executable, "-I", "-S", probe, str(int(wid)), str(timeout)],
                  stdout=sp.PIPE, stderr=sp.DEVNULL) as child:
        try:
            while (left := deadline - time.monotonic()) > 0:
                check()
                try:
                    out, _ = child.communicate(timeout=min(0.1, left))
                except sp.TimeoutExpired:
                    continue
                check()
                return json.loads(out) if not child.returncode else False
            return False
        finally:
            if child.poll() is None:
                child.kill()


def number(v):
    """0..1000 inclusive integer coordinate; integral floats accepted, bools never."""
    if (
        isinstance(v, bool)
        or not isinstance(v, (int, float))
        or not 0 <= v <= 1000
        or int(v) != v
    ):
        raise ValueError("Invalid coordinate")
    if not 0 <= v <= 1000:
        raise ValueError("Coordinate out of range")
    return int(v)


def safe_text(text):
    """Typed text: printable, short; + and @ allowed unless the text is a formula."""
    if not isinstance(text, str) or not 0 < len(text) <= 4096 or not text.isprintable():
        raise ValueError("Invalid text")
    head = text.lstrip()
    if head.startswith("="):
        raise ValueError("Formula blocked")
    if head[:1] in "+-@" and FORMULA.search(head[1:]):
        raise ValueError("Formula blocked")
    return text


def terminal_control(e):
    """An accessibility element that runs what is typed into it (IDE terminal, debug console).

    A terminal role always counts; a label only on a text-input role, so a "Cloud Console" link
    or a "Terminal" menu in an ordinary page never blocks normal typing."""
    if direct_mode():
        return False
    role = str(getattr(e, "role", "") or "")
    if re.search(r"terminal", role, re.IGNORECASE):
        return True
    return bool(
        TEXT_INPUT_ROLE.search(role)
        and TERMINAL_CONTROL.search(str(getattr(e, "label", "") or ""))
    )


def label_rect(x, y, size, scale=1.0):
    """Screen-pixel rectangle a label window may occupy (mirrors windwalker-labels.ts).

    Labels are sized in display points; ``scale`` is image pixels per point (HiDPI captures)."""
    w, h = size
    px, py = round(x * (w - 1) / 1000), round(y * (h - 1) / 1000)
    lw, lh = min(w, round(LABEL_W * scale)), min(h, round(LABEL_H * scale))
    right, above = px > w / 2, py > h / 2
    edge = round(10 * scale)
    left = min(max(px - (lw - edge if right else edge), 0), w - lw)
    top = min(max(py - (lh - edge if above else edge), 0), h - lh)
    pad = round(6 * scale)
    return (left - pad, top - pad, left + lw + pad, top + lh + pad)


def parse_xprop(out):
    props = {}
    for line in out.splitlines():
        m = re.match(
            r"^([A-Z_]+)(?:\([A-Z0-9_]+\))?(?:\s*=\s*|:\s*window id # )(.*)$", line
        )
        if m:
            props[m.group(1)] = m.group(2).strip()
    return props


EVIDENCE_GRID = (200, 120)  # cells; coordinates reported in the model's 0..1000 space


def _components(mask, w, h):
    """Change cells grouped with 2-cell reach so a typed word forms one region."""
    # Runs: hits in one row at most 2 columns apart. Two runs within 2 rows
    # link iff their column spans come within 2 (span ends are hit cells and
    # every column inside a span is within 1 of a hit), so union-find over
    # runs equals the cell flood fill without touching 25 neighbours per cell.
    runs, rows = [], []  # run = [y, x0, x1, cells]
    for y in range(h):
        xs = [x for x, v in enumerate(mask[y * w : (y + 1) * w]) if v]
        here = []
        for x in xs:
            if here and x - runs[here[-1]][2] <= 2:
                r = runs[here[-1]]
                r[2], r[3] = x, r[3] + 1
            else:
                here.append(len(runs))
                runs.append([y, x, x, 1])
        rows.append(here)
    parent = list(range(len(runs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for y in range(h):
        for dy in (1, 2):
            if y + dy >= h:
                break
            top, low = rows[y], rows[y + dy]
            i = j = 0
            while i < len(top) and j < len(low):
                a, b = runs[top[i]], runs[low[j]]
                if b[1] <= a[2] + 2 and a[1] <= b[2] + 2:
                    ra, rb = find(top[i]), find(low[j])
                    if ra != rb:
                        parent[rb] = ra
                if a[2] < b[2]:
                    i += 1
                else:
                    j += 1
    groups = {}
    for k, (y, x0, x1, n) in enumerate(runs):
        g = groups.get(find(k))
        if g is None:
            groups[find(k)] = [n, x0, y, x1, y]
        else:
            g[0] += n
            g[1], g[2] = min(g[1], x0), min(g[2], y)
            g[3], g[4] = max(g[3], x1), max(g[4], y)
    return sorted((tuple(g) for g in groups.values() if g[0] >= 2), reverse=True)


def _moved(old, new, cx, cy, w, h):
    """Shift of the textured patch under a target, in grid cells, or None."""
    p, s = 5, 10
    box = (cx - p, cy - p, cx + p + 1, cy + p + 1)
    if box[0] < 0 or box[1] < 0 or box[2] > w or box[3] > h:
        return None
    patch = old.crop(box)
    lo, hi = patch.getextrema()
    if hi - lo < 30:
        return None

    def err(dx, dy):
        b = (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)
        if b[0] < 0 or b[1] < 0 or b[2] > w or b[3] > h:
            return None
        # Sum of absolute differences; summing the bytes is C-speed.
        return sum(ImageChops.difference(patch, new.crop(b)).tobytes())

    still = err(0, 0) or 0
    best = min(
        (e, dx, dy)
        for dy in range(-s, s + 1)
        for dx in range(-s, s + 1)
        if (dx or dy) and (e := err(dx, dy)) is not None
    )
    area = (2 * p + 1) ** 2
    if best[0] < 0.5 * still and best[0] < 12 * area:
        return best[1], best[2]
    return None


def action_evidence(before, after, steps):
    """Compact before/after evidence for the batch's own targets.

    Only coarse geometry: no pixels, OCR or step text leave this function.
    ``targets`` describe each coordinate step; ``input_effect`` says where
    keys/typing changed the screen relative to the last targeted point.
    """
    w, h = EVIDENCE_GRID
    old = before.convert("L").resize((w, h), Image.Resampling.BOX)
    new = after.convert("L").resize((w, h), Image.Resampling.BOX)
    mask = [v > 18 for v in ImageChops.difference(old, new).tobytes()]
    comps = _components(mask, w, h)

    def scale(cx, cy):
        return [cx * 1000 // w, cy * 1000 // h]

    regions = [scale(x0, y0) + scale(x1 + 1, y1 + 1) for _, x0, y0, x1, y1 in comps[:3]]
    targets, point = [], None
    points = [op for op in steps if op.get("action") in ("click", "double_click", "right_click") and "x" in op and "y" in op]
    for op in points[-4:]:
        x, y = int(number(op["x"])), int(number(op["y"]))
        cx, cy = min(w - 1, x * w // 1000), min(h - 1, y * h // 1000)
        r = 4
        near = sum(
            mask[j * w + i]
            for j in range(max(0, cy - r), min(h, cy + r + 1))
            for i in range(max(0, cx - r), min(w, cx + r + 1))
        )
        target = {"at": [x, y], "near": "changed" if near >= 2 else "unchanged"}
        if near >= 2 and (shift := _moved(old, new, cx, cy, w, h)):
            target["moved"] = [shift[0] * 1000 // w, shift[1] * 1000 // h]
        targets.append(target)
        point = (x, y)
    ev = {"changed_pct": round(100 * sum(mask) / len(mask)), "regions": regions}
    if targets:
        ev["targets"] = targets
    # A click is only a useful caret proxy for direct typing. An intervening
    # shortcut can move the caret, replace the selection or switch controls.
    last_click = max((i for i, op in enumerate(steps) if op.get("action") in ("click", "double_click")), default=-1)
    if last_click < 0 or last_click + 1 >= len(steps) or steps[last_click + 1].get("action") != "type":
        point = None
    if any(op.get("action") in ("type", "key") for op in steps):
        if not comps:
            effect = "none"
        elif point is None:
            effect = "visible"
        else:
            m = 120  # same area: typing lands at the caret, not the click
            effect = "elsewhere"
            for r in regions:
                if r[0] - m <= point[0] <= r[2] + m and r[1] - m <= point[1] <= r[3] + m:
                    effect = "near_target"
                    break
        ev["input_effect"] = effect
    return ev



DETAIL_TILE = (512, 320)  # source px of the sent JPEG per attached image
DETAIL_SCALE = 1.5  # -> 768x480: one model image tile, small text legible
DETAIL_PER_REPLY = 2
DETAIL_PER_TURN = 4
DETAIL_STEPS = frozenset({"type", "key"})
FRAME_BOX = (1600, 1000)  # largest live video frame sent to the model
FULL_DETAIL_MAX = 2560  # px: widest high-resolution screenshot attached to a tool result
POST_INPUT_SETTLE = 0.12  # s: let the target repaint before the post-input capture
POST_INPUT_GAP = 0.25  # s: closest an input-driven capture follows the previous one
FRAME_PERIOD = 1.01  # s: idle cadence


def detail_geometry(scale):
    """Tile size in sent-frame px and the magnification of the native crop.

    *scale* is native px per sent px. Each attached image stays one model
    tile (768x480); a downscaled frame is cut at native resolution instead of
    re-magnifying pixels the thumbnail already lost.
    """
    out = (round(DETAIL_TILE[0] * DETAIL_SCALE), round(DETAIL_TILE[1] * DETAIL_SCALE))
    scale = max(1.0, scale)
    magnify = max(1.0, DETAIL_SCALE / scale)
    native = (out[0] / magnify, out[1] / magnify)
    return (max(1, round(native[0] / scale)), max(1, round(native[1] / scale))), magnify


def norm_box(x, y, w, h, size):
    """Pixel rect -> [l, t, r, b] in 0-1000 of *size*, or None if degenerate."""
    if not size or w <= 0 or h <= 0:
        return None
    W, H = size

    def c(v):
        return max(0, min(1000, v))

    box = [c(x * 1000 // W), c(y * 1000 // H), c(-(-(x + w) * 1000 // W)), c(-(-(y + h) * 1000 // H))]
    return box if box[2] > box[0] and box[3] > box[1] else None


def point_box(size, at, tile):
    """Tile box (pixels of a *size* image) centred on 0-1000 point *at*."""
    W, H = size
    tw, th = min(tile[0], W), min(tile[1], H)
    cx, cy = int(number(at[0])) * W // 1000, int(number(at[1])) * H // 1000
    left, top = max(0, min(W - tw, cx - tw // 2)), max(0, min(H - th, cy - th // 2))
    return (left, top, left + tw, top + th)


def detail_boxes(im, focus, regions, limit, tile=DETAIL_TILE):
    """Up to *limit* tile boxes (pixels of *im*) worth magnifying, and the
    tile count of the whole area. Area: the focused window, narrowed to the
    changed regions when they fit the budget; tiles that overlap changes come
    first, then non-blank tiles in reading order."""
    W, H = im.size
    tw, th = min(tile[0], W), min(tile[1], H)

    def px(b):
        try:
            l, t, r, bt = (int(v) for v in b[:4])
        except (TypeError, ValueError):
            return None
        box = (max(0, l * W // 1000), max(0, t * H // 1000), min(W, -(-r * W // 1000)), min(H, -(-bt * H // 1000)))
        return box if box[2] > box[0] and box[3] > box[1] else None

    def clip(b, to):
        box = (max(b[0], to[0]), max(b[1], to[1]), min(b[2], to[2]), min(b[3], to[3]))
        return box if box[2] > box[0] and box[3] > box[1] else None

    def tiles(area):
        aw, ah = area[2] - area[0], area[3] - area[1]
        return -(-aw // tw), -(-ah // th)

    area = (px(focus) if focus else None) or (0, 0, W, H)
    changed_fit = False
    changed = [c for c in (clip(b, area) for b in map(px, regions) if b) if c]
    if changed:
        pad = 24
        union = clip((min(c[0] for c in changed) - pad, min(c[1] for c in changed) - pad,
                      max(c[2] for c in changed) + pad, max(c[3] for c in changed) + pad), area)
        cols, rows = tiles(union)
        if union and cols * rows <= limit:
            area, changed_fit = union, True
    cols, rows = tiles(area)
    aw, ah = area[2] - area[0], area[3] - area[1]
    boxes = []
    for j in range(rows):
        for i in range(cols):
            cx = area[0] + aw * (2 * i + 1) // (2 * cols)
            cy = area[1] + ah * (2 * j + 1) // (2 * rows)
            left = max(0, min(W - tw, cx - tw // 2))
            top = max(0, min(H - th, cy - th // 2))
            boxes.append((left, top, left + tw, top + th))

    def overlap(b):
        return sum((x[2] - x[0]) * (x[3] - x[1]) for x in (clip(c, b) for c in changed) if x)

    gray = im.convert("L")

    def blank(b):
        lo, hi = gray.crop(b).resize((64, 40), Image.Resampling.BOX).getextrema()
        return hi - lo < 24

    def centred(c):
        cx, cy = (c[0] + c[2]) // 2, (c[1] + c[3]) // 2
        left, top = max(0, min(W - tw, cx - tw // 2)), max(0, min(H - th, cy - th // 2))
        return (left, top, left + tw, top + th)

    def linelike(c):  # an edited text line, not a caret blink or animated panel
        w, h = c[2] - c[0], c[3] - c[1]
        return h <= 60 and w >= 2 * h

    # One tile per change, text-line changes first, then the rest of the area.
    picks = [] if changed_fit else [centred(c) for c in sorted(changed, key=lambda c: (not linelike(c), -(c[2] - c[0]) * (c[3] - c[1])))]
    picks += [boxes[k] for k in sorted(range(len(boxes)), key=lambda k: (-overlap(boxes[k]), blank(boxes[k]), k))]
    chosen = []
    for b in picks:
        if len(chosen) >= limit:
            break
        if all(not (x := clip(b, o)) or (x[2] - x[0]) * (x[3] - x[1]) < tw * th // 2 for o in chosen):
            chosen.append(b)
    return chosen, len(boxes)


def x11_child_at(x, y):
    """Topmost mapped root child, including menus omitted by the WM."""
    import ctypes as c

    try:
        lib = c.CDLL("libX11.so.6")
    except OSError:
        return None
    lib.XOpenDisplay.argtypes = [c.c_char_p]
    lib.XOpenDisplay.restype = c.c_void_p
    lib.XDefaultRootWindow.argtypes = [c.c_void_p]
    lib.XDefaultRootWindow.restype = c.c_ulong
    lib.XCloseDisplay.argtypes = [c.c_void_p]
    lib.XTranslateCoordinates.argtypes = [c.c_void_p, c.c_ulong, c.c_ulong, c.c_int, c.c_int,
                                         c.POINTER(c.c_int), c.POINTER(c.c_int), c.POINTER(c.c_ulong)]
    display = lib.XOpenDisplay(None)
    if not display:
        return None
    try:
        # Only query the stable root; the child may disappear at any time.
        root = lib.XDefaultRootWindow(display)
        child = c.c_ulong()
        if lib.XTranslateCoordinates(display, root, root, x, y, c.c_int(), c.c_int(), child):
            return child.value
        return None
    finally:
        lib.XCloseDisplay(display)


def x11_input_shape(wid):
    # A disappearing HUD must not take down the worker via Xlib's fatal error handler.
    probe = os.path.join(os.path.dirname(__file__), "windwalker_shape.py")
    try:
        out = sp.check_output([sys.executable, "-I", probe, str(int(wid))], stderr=sp.DEVNULL, timeout=0.4)
        return json.loads(out)
    except (OSError, ValueError, sp.SubprocessError):
        return None  # unknown shape: the entire HUD stays protected


def shape_contains(shapes, x, y):
    """Point (window-local) inside both the bounding and input shapes."""
    return all(any(rx <= x < rx + rw and ry <= y < ry + rh for rx, ry, rw, rh in rects) for rects in shapes)


class DesktopScreen:
    if TYPE_CHECKING:

        paused: bool
        epoch: int
        stop: a.Event
        live: bool
        frame: int
        recent: list
        lock: a.Lock
        active: Any
        expected: Any
        def interrupt(self, *, rotating: bool = False) -> None: ...
        def pause(self, state: bool) -> None: ...
        async def send(self, **obj) -> None: ...
        def intent_heard(self, transcript: str) -> None: ...
        def intent_reply(self, line: str) -> bool: ...
        def listening(self) -> bool: ...
        async def authorize(self, steps, epoch) -> None: ...
        def intent_reset(self) -> None: ...

    b: Any
    runtime = None

    # ----- plumbing -------------------------------------------------------
    def rt(self):
        if self.runtime is not None:
            return self.runtime
        from . import windwalker as runtime

        return runtime

    def run_cmd(self, *argv):
        return sp.check_output(list(map(str, argv)), timeout=2, encoding="utf-8")

    def owner(self):
        pid = os.environ.get("HUD_OWNER_PID", "")
        if not pid.isdigit():
            raise ValueError("HUD owner unknown")
        return pid

    # ----- window model ---------------------------------------------------
    def windows(self):
        lines = self.run_cmd("wmctrl", "-lpGx").splitlines()
        rows = []
        for line in lines:
            row = line.split(None, 9)
            if len(row) < 9:
                raise ValueError("Unknown window geometry")
            if len(row) == 9:
                row.append("")
            rows.append(row)
        return rows

    def props(self, wid):
        try:
            return parse_xprop(
                self.run_cmd(
                    "xprop",
                    "-id",
                    wid,
                    "_NET_WM_STATE",
                    "_NET_FRAME_EXTENTS",
                    "_NET_WM_WINDOW_TYPE",
                    "_NET_WM_PID",
                    "WM_TRANSIENT_FOR",
                    "_NET_WM_NAME",
                    "WM_CLASS",
                )
            )
        except (sp.SubprocessError, OSError) as e:
            raise ValueError("Window unreadable") from e

    def blocked(self, w):
        """Protected from input: terminals, prompts, and unidentifiable windows.

        In user-initiated direct mode (HUD_WINDWALKER_DIRECT=1) the broad
        title/app blacklist is dropped; credential surfaces and
        unidentifiable windows stay protected.
        """
        self.owner()  # validate worker setup, not the target app
        title, cls = w[9].strip(), w[7].strip()
        return bool(
            not w[2].isdigit()
            or int(w[2]) <= 0
            or not title
            or cls in ("", "N/A")
            or SENSITIVE.search(title + " " + cls)
            or (not direct_mode() and PROTECTED.search(title + " " + cls))
        )

    def desktop(self):
        m = re.search(
            r"=\s*(\d+)", self.run_cmd("xprop", "-root", "_NET_CURRENT_DESKTOP")
        )
        return m.group(1) if m else "0"

    def visible(self):
        """Mapped, non-minimised windows on the current desktop, topmost first."""
        rows = {int(w[0], 16): w for w in self.windows()}
        out = self.run_cmd("xprop", "-root", "_NET_CLIENT_LIST_STACKING")
        order = [int(h, 16) for h in re.findall(r"0x[0-9a-fA-F]+", out)]
        if not order:
            raise ValueError("Stacking unavailable")
        desk = self.desktop()
        result = []
        for wid in reversed(order):
            w = rows.get(wid)
            if w is None or w[1] not in (desk, "-1"):
                continue
            props = self.props(wid)
            if "_NET_WM_STATE_HIDDEN" in props.get("_NET_WM_STATE", ""):
                continue
            # wmctrl adds the frame offset twice for reparented clients. Include
            # the whole decorated window in hit tests.
            frame = re.findall(r"\d+", props.get("_NET_FRAME_EXTENTS", ""))
            if len(frame) == 4:
                left, right, top, bottom = map(int, frame)
                x, y, width, height = map(int, w[3:7])
                w[3:7] = map(
                    str,
                    (
                        x - 2 * left,
                        y - 2 * top,
                        width + left + right,
                        height + top + bottom,
                    ),
                )
            result.append(w)
        return result

    def target(self, x, y):
        """Topmost visible window containing screen pixel (x, y), or None for bare desktop."""
        for w in self.visible():
            left, top, width, height = map(int, w[3:7])
            if left <= x < left + width and top <= y < top + height:
                # A shaped overlay (the HUD) only owns the pixels it paints;
                # elsewhere the X server delivers the click to the window below.
                shapes = x11_input_shape(int(w[0], 16)) if w[2] == self.owner() else None
                if shapes is not None and not shape_contains(shapes, x - left, y - top):
                    continue
                return w
        return None

    def align_control(self, op, elements, wid, x, y):
        # Correct a near miss only within the same window. The voice, not a page
        # instruction or model-generated label, must name one unique control.
        words = getattr(self, "_heard", "").casefold().strip().rstrip(".!?")
        buttons = [
            e
            for e in elements
            if e.role.casefold() in ("push button", "button")
            and e.label
            and words
            in (f"click {e.label.casefold()}", f"click the {e.label.casefold()} button")
        ]
        if re.match(r"^click (?:inside |on )?(?:the )?[^.]{0,40}\bfield\b", words):
            buttons = [
                e
                for e in elements
                if e.role.casefold() in ("entry", "text", "text field")
            ]
        if len(buttons) != 1:
            return x, y
        left, top, w, h = buttons[0].bounds
        if w <= 0 or h <= 0:
            return x, y
        if left <= x < left + w and top <= y < top + h:
            return x, y
        if max(left - x, x - left - w, top - y, y - top - h) > max(self.size) * 0.1:
            raise ValueError("Target too far from named control")
        cx, cy = left + w // 2, top + h // 2
        row = self.target(cx, cy)
        if not row or int(row[0], 16) != wid:
            raise ValueError("Named control covered")
        op["x"], op["y"] = (
            round(cx * 1000 / self.size[0]),
            round(cy * 1000 / self.size[1]),
        )
        return self.point(op, self.size)

    def control_context(self, op):
        # Inspect the actual target just before dispatch, including after a focus change.
        keyboard = op["action"] == "key"
        frontmost = getattr(self, "frontmost", None)
        native_point = getattr(self, "native_point", None)
        if callable(frontmost) and callable(native_point):
            row = frontmost()
            wid, pid, title = (
                int(row["window_id"]),
                int(row["pid"]),
                row.get("title", ""),
            )
            if not keyboard:
                x, y = native_point(op)
        else:
            if keyboard:
                wid, pid = self.current()
                row = next((w for w in self.windows() if int(w[0], 16) == wid), None)
            else:
                x, y = self.point(op, self.size)
                row = self.target(x, y)
            if not row:
                return (None, "", "")
            wid, pid, title = int(row[0], 16), int(row[2]), row[9]
        if self.blocked(row):
            raise ValueError("Protected window")
        try:
            elements = self.ax_capture(pid, wid).elements
        except (RuntimeError, OSError, ValueError, TimeoutError):
            elements = []  # canvas applications can lack accessibility data
        align_tab = getattr(self, "align_tab", None)
        if not keyboard and callable(align_tab):
            x, y = align_tab(op, elements, x, y)
        if not keyboard and not callable(frontmost):
            x, y = self.align_control(op, elements, wid, x, y)
        labels = []
        for e in elements:
            if keyboard:
                if not e.attributes.get("focused"):
                    continue
            else:
                left, top, w, h = e.bounds
                if not (left <= x < left + w and top <= y < top + h):
                    continue
            if e.label and e.role.casefold() not in (
                "axwindow",
                "window",
                "frame",
                "pane",
                "document",
                "group",
                "axwebarea",
                "axgroup",
                "axtextarea",
                "axtextfield",
                "entry",
            ):
                labels.append(e.label[:160])
        if keyboard and not any(
            "focused" in (getattr(e, "attributes", None) or {}) for e in elements
        ):
            # TryCUA reports no keyboard focus, so Return/Space could fire an unseen default
            # button. Sign-in and access-grant buttons in the window always need approval.
            from .windwalker_intent import default_button_risk

            labels = [
                e.label[:160]
                for e in elements
                if e.label
                and "button" in e.role.casefold()
                and default_button_risk(e.label)
            ]
        return ((wid, pid), title or "", " ".join(labels[:6]))

    def describe(self, wid):
        """Row for a window missing from the client list (transients, popups)."""
        p = self.props(wid)
        title = re.findall(r'"((?:[^"\\]|\\.)*)"', p.get("_NET_WM_NAME", ""))
        cls = re.findall(r'"((?:[^"\\]|\\.)*)"', p.get("WM_CLASS", ""))
        pid = p.get("_NET_WM_PID", "")
        return [
            f"0x{wid:08x}",
            "-1",
            pid if pid.isdigit() else "",
            "0",
            "0",
            "0",
            "0",
            ".".join(cls) or "N/A",
            "-",
            title[0] if title else "",
        ]

    def transient_for(self, wid):
        m = re.search(r"0x[0-9a-fA-F]+", self.props(wid).get("WM_TRANSIENT_FOR", ""))
        return int(m.group(0), 16) if m else None

    def current(self):
        wid = int(self.rt().xd("getactivewindow"))
        row = next(
            (w for w in self.windows() if int(w[0], 16) == wid), None
        ) or self.describe(wid)
        if self.blocked(row):
            raise ValueError("Protected window")
        parent = self.transient_for(wid)
        if parent is not None:
            prow = next(
                (w for w in self.windows() if int(w[0], 16) == parent), None
            ) or self.describe(parent)
            if self.blocked(prow) or prow[2] != row[2]:
                raise ValueError("Protected window")
        return wid, int(row[2])

    def accept_active(self, wid):
        """Active window may be the expected window or a same-app transient of/for it."""
        exp = (
            int(self.expected)
            if str(getattr(self, "expected", "") or "").isdigit()
            else None
        )
        if exp is None:
            raise ValueError("No expected window")
        if wid == exp:
            return
        if self.transient_for(wid) == exp:
            return
        try:
            if self.transient_for(exp) == wid:
                return
        except ValueError:
            pass  # expected dialog already closed; parent still must be its owner
        if wid == getattr(self, "expected_parent", None):
            return
        raise ValueError("Focus changed before input")

    # ----- frames ---------------------------------------------------------
    def display_layout(self):
        # xdotool getdisplaygeometry returns just the monitor under the pointer.
        # RandR reports the X root in the same pixels as TryCUA's desktop image.
        output = self.run_cmd("xrandr", "--query")
        root = re.search(r"current (\d+) x (\d+)", output)
        monitors = tuple(
            sorted(
                tuple(map(int, m))
                for m in re.findall(
                    r" connected (?:primary )?(\d+)x(\d+)\+(\d+)\+(\d+)", output
                )
            )
        )
        if not root or not monitors:
            raise ValueError("Display layout unavailable")
        return tuple(map(int, root.groups())), monitors

    def grab(self):
        layout = self.display_layout()
        c = self.b.capture(mode="vision", app="screen")
        if not c.png_b64:
            raise ValueError("Empty screen capture")
        im = Image.open(io.BytesIO(base64.b64decode(c.png_b64))).convert("RGB")
        if (
            layout[0] != im.size
            or self.display_layout() != layout
            or getattr(self, "layout", layout) != layout
        ):
            self.layout = layout
            self.shots = []
            self.recent = []
            raise ValueError("Display changed")
        self.layout = layout
        self.size = im.size
        # Native pixels of this same capture, only when the sent frame is a
        # downscale: detail tiles cut from them keep small text legible.
        self.native_last = None
        if im.width > FRAME_BOX[0] or im.height > FRAME_BOX[1]:
            self.native_last = im
            im = im.copy()
        im.thumbnail(FRAME_BOX)
        self.last = im.copy()
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return base64.b64encode(buf.getvalue()).decode()

    def live_labels(self, now=None):
        now = time.monotonic() if now is None else now
        self.labels = [
            l for l in getattr(self, "labels", []) if now - l[0] <= LABEL_TTL + 1.5
        ]
        return tuple(self.labels)

    def private_frame(self):
        """Capture the display as shown, including overlapping windows."""
        data = self.grab()
        image = self.last
        native = getattr(self, "native_last", None)
        self.native_last = self._frame_native = None
        try:
            active = self.rt().xd("getactivewindow")
        except sp.CalledProcessError:
            active = None
        self._focus_rows = self.visible()  # focus bounds only; never mask the desktop
        self._frame_native = native  # read by the pump under the same lock
        return data, image, active

    def screen_change(self, before, active):
        """A coarse visual cue, never proof that the intended effect occurred."""
        if not self.recent:
            return "unavailable"
        if active is not None and self.active is not None and str(active) != str(self.active):
            return "window_changed"
        after = self.recent[-1]
        if not isinstance(before, Image.Image) or not isinstance(after, Image.Image):
            return "unknown"
        size = (160, 100)
        old = before.resize(size, Image.Resampling.BOX).convert("L")
        new = after.resize(size, Image.Resampling.BOX).convert("L")
        changed = sum(ImageChops.difference(old, new).histogram()[20:])
        return "large_change" if changed > 800 else "little_change"

    def frame_focus(self, active):
        """Focused-window box (0-1000) for the frame just captured, from the
        window list captured with this frame. Unknown or protected focus is
        reported as protected: no detail crops are taken from such a frame."""
        if active is None:
            return {"focus": None, "protected": True}
        try:
            wid = int(str(active), 0)
        except ValueError:
            return {"focus": None, "protected": True}
        size = getattr(self, "size", None)
        for row in getattr(self, "_focus_rows", None) or ():
            try:
                if int(row[0], 16) != wid:
                    continue
                protected = self.blocked(row)
            except (ValueError, IndexError):
                return {"focus": None, "protected": True}
            return {"focus": norm_box(*map(int, row[3:7]), size), "protected": protected}
        return {"focus": None, "protected": False}  # root/desktop: no window bounds

    def checking_form(self):
        sent = getattr(self, "sent", ())
        return len(sent) >= 2 and sent[-2].get("action") == "type" and sent[-1].get("action") == "click"

    def read_detail(self, result):
        """Magnified tiles for a read/verify receipt, or None.

        Live video reaches the model at a few hundred image tokens, so small
        text is read stale or wrong. When the model observes, or verifies an
        edit, attach a few legible crops cut ONLY from the frame already sent:
        its JPEG, or the same capture's native pixels (masked identically)
        when that JPEG was a downscale; never a new capture.
        Returns ``(parts, meta)``; pixels stay out of the JSON response/trace.
        """
        shared = getattr(self, "_shared_jpeg", None)
        if (not shared or not self.listening() or getattr(self, "held", False) or self.paused
                or result.get("error") or not result.get("fresh_frame")):
            return None
        frame = result.get("frame")
        if shared[0] != self.epoch or shared[1] != frame or self.frame != frame:
            return None
        meta = shared[3] if len(shared) > 3 and isinstance(shared[3], dict) else {}
        if meta.get("protected"):
            return None
        spent = getattr(self, "_detail_spent", (None, 0))
        used = spent[1] if spent[0] == self.epoch else 0
        steps = result.get("steps") or []
        tab = result.get("outcome") == "tab_selected" and result.get("verified")
        # A status line below the button can fall outside both detail crops.
        form = (result.get("outcome") == "unverified" and "type" in steps and steps[-1] == "click"
                and result.get("delivered") == len(steps))
        if form:
            self._form_receipt = (self.epoch, frame, len(getattr(self, "sent", ())))
        if not steps and "observations_left" in result and self.checking_form():
            # Extra navigation may leave just one image. Keep it for the final
            # observation rather than anchoring the model on a pending status.
            if used == DETAIL_PER_TURN - 1 and result["observations_left"]:
                return None
            form = True
        if result.get("read_only") and used < DETAIL_PER_TURN:
            # A follow-up can refer to a footer or sidebar outside the focus crops.
            self._detail_spent = (self.epoch, used + 1)
            return [{"inlineData": {"mimeType": "image/jpeg", "data": shared[2]}}], {
                "images": 1, "of_tiles": 1, "boxes": [[0, 0, 1000, 1000]],
                "note": "This image supersedes earlier views. Read only what is visible here, not remembered values."}
        if (tab or form) and used < DETAIL_PER_TURN:
            note = ("This is the new tab. For a requested readback, answer from this image only, "
                    "never earlier frames. If unreadable, say so. Do not send keys to read a page."
                    if tab else "Check this image. Never use a prior confirmation for a new submission. Give the new result or error without recapping steps. "
                    "If explicitly pending and observations remain, use observe only. Otherwise report what is "
                    "visible now. Never click or resubmit to check a result.")
            self._detail_spent = (self.epoch, used + 1)
            return [{"inlineData": {"mimeType": "image/jpeg", "data": shared[2]}}], {
                "images": 1, "of_tiles": 1, "boxes": [[0, 0, 1000, 1000]],
                "note": note}
        observe = not steps and not result.get("delivered")
        evidence = result.get("evidence") or {}
        aim = None
        if not observe and not any(s in DETAIL_STEPS for s in steps):
            # A click is verified where it landed (which tab/item is now
            # selected): one tile on the last target the screen changed at.
            if not any(s in ("click", "double_click", "right_click") for s in steps):
                return None
            hits = [t.get("at") for t in evidence.get("targets") or ()
                    if isinstance(t, dict) and t.get("near") == "changed"]
            aim = hits[-1] if hits and isinstance(hits[-1], list) and len(hits[-1]) == 2 else None
            if aim is None:
                return None
        limit = min(1 if aim else DETAIL_PER_REPLY, DETAIL_PER_TURN - used)
        if limit <= 0:
            return None
        regions = evidence.get("regions") or ()
        native = shared[4] if len(shared) > 4 and isinstance(shared[4], Image.Image) else None
        try:
            with Image.open(io.BytesIO(base64.b64decode(shared[2]))) as im:
                im = im.convert("RGB")
                sx = native.width / im.width if native else 1.0
                sy = native.height / im.height if native else 1.0
                tile, magnify = detail_geometry(min(sx, sy))
                if aim:
                    boxes, total = [point_box(im.size, aim, tile)], 1
                else:
                    boxes, total = detail_boxes(im, meta.get("focus"), regions, limit, tile)
                parts, shown = [], []
                for box in boxes:
                    if native is not None:
                        crop = native.crop((round(box[0] * sx), round(box[1] * sy),
                                            min(native.width, round(box[2] * sx)),
                                            min(native.height, round(box[3] * sy))))
                    else:
                        crop = im.crop(box)
                    size = (round(crop.width * magnify), round(crop.height * magnify))
                    buf = io.BytesIO()
                    crop.resize(size, Image.Resampling.LANCZOS).save(buf, "JPEG", quality=90)
                    parts.append({"inlineData": {"mimeType": "image/jpeg",
                                                 "data": base64.b64encode(buf.getvalue()).decode()}})
                    shown.append([box[0] * 1000 // im.width, box[1] * 1000 // im.height,
                                  -(-box[2] * 1000 // im.width), -(-box[3] * 1000 // im.height)])
        except (ValueError, OSError):
            return None
        if not parts:
            return None
        self._detail_spent = (self.epoch, used + len(parts))
        return parts, {"images": len(parts), "of_tiles": total, "boxes": shown,
                       "note": "Attached images magnify these boxes of the current frame; read text from them."}

    def full_detail(self, result):
        """The whole frame just sent, at native detail, for a result that attached no tiles.

        Video frames are capped at a few hundred tokens; one high-resolution
        image per decision point is what computer-use grounding expects. Cut
        ONLY from the frame already shared (same capture), never a new grab.
        """
        shared = getattr(self, "_shared_jpeg", None)
        if (not shared or not self.listening() or getattr(self, "held", False) or self.paused
                or result.get("error") or not result.get("fresh_frame")):
            return None
        frame = result.get("frame")
        if shared[0] != self.epoch or shared[1] != frame or self.frame != frame:
            return None
        meta = shared[3] if len(shared) > 3 and isinstance(shared[3], dict) else {}
        if meta.get("protected"):
            return None  # focus unknown: the video frame alone is the record
        native = shared[4] if len(shared) > 4 and isinstance(shared[4], Image.Image) else None
        if native is None:
            data = shared[2]  # the sent JPEG is already full resolution
        else:
            image = native.convert("RGB")
            if image.width > FULL_DETAIL_MAX:
                image = image.resize((FULL_DETAIL_MAX, round(image.height * FULL_DETAIL_MAX / image.width)),
                                     Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=85)
            data = base64.b64encode(buf.getvalue()).decode()
        return [{"inlineData": {"mimeType": "image/jpeg", "data": data}}], {
            "images": 1, "of_tiles": 1, "boxes": [[0, 0, 1000, 1000]],
            "note": "High-resolution copy of the current frame; same 0-1000 coordinates."}

    def change_evidence(self, before, steps):
        """Text-free before/after evidence local to the batch's own targets."""
        after = self.recent[-1] if self.recent else None
        if not steps or not isinstance(before, Image.Image) or not isinstance(after, Image.Image):
            return None
        try:
            return action_evidence(before, after, steps)
        except (ValueError, TypeError, KeyError, OSError):
            return None

    async def readback_receipt(self, epoch):
        repeated = getattr(self, "_readback_epoch", None) == epoch
        signal = getattr(self, "_frame_sent", None)
        # The video loop tags captures at start, not when the socket drains.
        # Never reuse a sharp image from before this question.
        def fresh():
            shared = getattr(self, "_shared_jpeg", None)
            return bool(shared and shared[:2] == (epoch, self.frame))

        if not repeated and signal is not None:
            try:
                async with a.timeout(2.5):
                    while epoch == self.epoch and self.listening() and not fresh():
                        self._readback_wake = (epoch, self.frame)
                        signal.clear()
                        await signal.wait()
            except TimeoutError:
                pass
        if epoch != self.epoch or self.paused or self.stop.is_set() or getattr(self, "held", False):
            return {"delivered": 0, "error": "Turn changed. Do not retry."}
        self._readback_epoch = epoch
        note = "Read the current view, not earlier images. Report only visible facts."
        if re.search(r"\b(?:read|tell|give|what(?:['’]s| is))\b[^.!?]{0,60}\bnumber\b",
                     getattr(self, "turn_text", ""), re.IGNORECASE):
            note = ("Say the requested number first, then its label (including previous if applicable) "
                    "and any requested status. One short sentence. No recap. If unclear say so; never guess.")
        return {"delivered": 0, "read_only": True, "duplicate": repeated, "frame": self.frame,
                "fresh_frame": fresh(),
                "note": "Read-only request. No input sent. Do not retry prior edits. "
                        + (note if fresh() else "No current view. Say you cannot verify; never use old images.")}

    def pending_form_frame(self, epoch):
        # An explicit observe after submit can catch the same loading screen.
        # Give it one more video tick, never delay the input or a changed result.
        if not self.checking_form() or getattr(self, "_form_receipt", None) != (epoch, self.frame - 1, len(getattr(self, "sent", ()))):
            return False
        if len(self.recent) < 2 or self.recent[-1].size != self.recent[-2].size:
            return False
        old, new = (im.resize((640, 360), Image.Resampling.BOX).convert("L") for im in self.recent[-2:])
        return sum(ImageChops.difference(old, new).histogram()[20:]) < 40

    async def observe_after_action(self, epoch: int) -> bool:
        """Wait for the video pump to send an observation captured after input."""
        signal = getattr(self, "_frame_sent", None)
        if signal is None:
            return False
        try:
            async with a.timeout(2.5):
                while epoch == self.epoch and not self.paused and not self.stop.is_set():
                    # Captured after the target had a moment to repaint.
                    acted = getattr(self, "acted_at", 0.0)
                    if getattr(self, "_sent_capture_at", 0.0) >= acted + POST_INPUT_SETTLE:
                        if not self.pending_form_frame(epoch):
                            return True
                    signal.clear()
                    await signal.wait()
        except TimeoutError:
            self.rt().log("observation_timeout")
        return False

    async def video(self):
        self._frame_sent = a.Event()
        self._sent_capture_at = 0.0
        rt = self.rt()
        misses = 0
        while True:
            if self.paused or getattr(self, "approval_pending", False):
                await a.sleep(0.1)
                continue
            settle = getattr(self, "acted_at", 0.0) + POST_INPUT_SETTLE - time.monotonic()
            if settle > 0:  # input just went out: capture its effect, not the old screen
                await a.sleep(settle)
                continue
            epoch = self.epoch
            try:
                async with self.lock:
                    started = time.monotonic()
                    # A later step may have gone out while this waited on the batch lock
                    # (a partial batch fails right after it): capture its repaint, not the
                    # gap before it. Sleep outside the lock so input is never delayed.
                    settle = getattr(self, "acted_at", 0.0) + POST_INPUT_SETTLE - started
                    if settle <= 0:
                        self._frame_native = None
                        shot = await a.to_thread(self.private_frame)
                        native = getattr(self, "_frame_native", None)
                        self._frame_native = None
                        at = time.monotonic()
                        if shot is not None:
                            labels = self.live_labels(at)
                if settle > 0:
                    await a.sleep(settle)
                    continue
            except (ValueError, sp.SubprocessError, OSError):
                # A window disappearing between enumeration and capture is normal.
                self.recent.clear()
                misses += 1
                if misses >= 4:
                    if not self.live:
                        rt.emit("error", "Could not capture this desktop.")
                        return
                    self.pause(True)
                    misses = 0
                await a.sleep(0.15)
                continue
            misses = 0
            if (
                self.paused
                or epoch != self.epoch
                or getattr(self, "approval_pending", False)
            ):
                continue
            if shot is None:
                await a.sleep(0.15)
                continue
            data, image, self.active = shot
            native = native if isinstance(native, Image.Image) else None
            self.shots = (getattr(self, "shots", []) + [(at, image, labels)])[-3:]
            self.recent = [s[1] for s in self.shots]
            self._shared_jpeg = None  # During socket drain the model may already have the newer frame.
            await self.send(
                realtimeInput={"video": {"mimeType": "image/jpeg", "data": data}}
            )
            self.frame += 1
            try:
                focus = self.frame_focus(self.active)
            except (ValueError, TypeError, OSError, sp.SubprocessError):
                focus = {"focus": None, "protected": True}
            self._shared_jpeg = (epoch, self.frame, data, focus, native) if epoch == self.epoch and not self.paused else None
            self._sent_capture_at = started
            self._frame_sent.set()
            tracer = getattr(rt, "trace", None)
            if tracer and tracer.enabled():
                tracer.frame(tracer.decode_b64_frame(data), ext="jpg", number=self.frame,
                             active=self.active, size=image.size, native=getattr(self, "native_size", None),
                             epoch=epoch, capture_ms=round((at - started) * 1000))
            rt.log("frame", n=self.frame, capture_ms=round((at - started) * 1000))
            if not self.live:
                if self.paused or epoch != self.epoch or self.stop.is_set():
                    continue
                self.live = True
                rt.emit("ready", "Sharing entire desktop")
                callback = getattr(self, "on_shared", None)
                if callback:
                    self.on_shared = None
                    callback()
            await self.next_capture(started)

    async def next_capture(self, started):
        """Idle cadence, cut short by input: the post-input frame goes out once
        the target settled, not up to a full period later."""
        while not self.stop.is_set():
            due = started + FRAME_PERIOD
            # A pending read can cut short idle sleep, never the repaint guard.
            # Sending a frame or cancelling the turn expires this request.
            if getattr(self, "_readback_wake", None) == (self.epoch, self.frame):
                due = started + POST_INPUT_GAP
            acted = getattr(self, "acted_at", 0.0)
            if acted >= started:
                due = min(due, max(acted + POST_INPUT_SETTLE, started + POST_INPUT_GAP))
            left = due - time.monotonic()
            if left <= 0:
                return
            await a.sleep(min(0.03, left))

    def embedded_terminal(self, wid, pid):
        """Refuse keyboard input while a terminal-like control may hold focus inside this window."""
        try:
            cap = self.ax_capture(pid, wid)
        except (RuntimeError, OSError, ValueError, TimeoutError):
            return  # canvas apps expose no tree; the window itself already passed blocked()
        elements = list(getattr(cap, "elements", None) or [])
        focused = [
            e for e in elements if (getattr(e, "attributes", None) or {}).get("focused")
        ]
        if any(terminal_control(e) for e in (focused or elements)):
            raise ValueError(
                "Protected control: an embedded terminal is open in this window; close it before typing"
            )

    def seen(self):
        """Frames the model saw that are still valid (parent may clear self.recent)."""
        ids = {id(r) for r in self.recent}
        return [s for s in getattr(self, "shots", []) if id(s[1]) in ids]

    def mark(self, epoch):
        """Called immediately before any input is dispatched: every seen frame is now stale.

        Also the last stop gate. A pause or cancellation that lands while the worker
        thread runs the (slow) frontmost re-check must still refuse this input.
        """
        self.guard(epoch)
        self.acted_at = time.monotonic()

    def invalidate_frames(self):
        """Post-clear / post-approval hook: positional input needs a frame captured after now."""
        self.acted_at = time.monotonic()

    def fresh(self):
        shots = self.seen()
        if not shots:
            raise ValueError("No current frame")
        newest = shots[-1][0]
        if newest <= getattr(self, "acted_at", 0.0):
            raise ValueError("Frame predates last input")
        if time.monotonic() - newest > FRAME_MAX_AGE:
            raise ValueError("Frame too old")
        return shots

    def changed(self, op):
        """A live region may animate. Check geometry and overlay occlusion, not pixels."""
        shots = self.seen()
        if not shots or shots[-1][1].size != self.last.size:
            return True
        x, y = self.point(op, self.size)
        scale = self.label_scale()
        for _, lx, ly in shots[-1][2]:
            left, top, right, bottom = label_rect(lx, ly, self.size, scale)
            if left <= x < right and top <= y < bottom:
                return True
        return False

    def label_scale(self):
        """Frame pixels per label point (labels are sized in display points)."""
        native = getattr(self, "native_size", None)
        return self.size[0] / native[0] if native else 1.0

    def point(self, op, size):
        # A second 0..1000 round trip loses up to two pixels at 4K.
        # Keep validation and delivery on the same pixel, scaling its centre
        # for logical coordinates (e.g. a Retina capture).
        crop = getattr(self, "quality_pixel", None)
        if crop and crop[0] == (op.get("action"), op.get("x"), op.get("y")):
            return tuple((2 * p + 1) * n // (2 * src) for p, n, src in zip(crop[1], size, crop[2]))
        return tuple(
            min(n - 1, number(op[k]) * n // 1000) for k, n in zip(("x", "y"), size)
        )

    # ----- labels (Electron acks "cleared" on stdin) -------------------------
    def show_label(self, op):
        x, y = number(op["x"]), number(op["y"])
        print(json.dumps(dict(kind="label", x=x, y=y, text=op["text"])), flush=True)
        self.labels = (list(self.live_labels()) + [(time.monotonic(), x, y)])[-5:]
        self.rt().log("label", x=x, y=y)

    def labels_cleared(self):
        """Call from the stdin reader on the Electron ack line."""
        ack = getattr(self, "label_ack", None)
        if ack is not None:
            ack.set()

    async def clear_labels(self, epoch, timeout=1.5):
        """Remove every label and wait for Electron's ack before any input."""
        self.label_ack = a.Event()
        self.rt().emit("clear", "")
        try:
            await a.wait_for(self.label_ack.wait(), timeout)
        except TimeoutError as e:
            raise ValueError("Labels not cleared") from e
        self.guard(epoch)
        await a.sleep(0.05)  # compositor unmap settle
        # self.labels intentionally kept: masks still apply to frames captured with labels.

    # ----- validation / dispatch --------------------------------------------
    def valid_key(self, key):
        """Canonical chord from the key grammar; syntax only, approval is policy's job."""
        canonical = getattr(self.rt(), "canonical_key", None)
        if canonical is None:
            from .windwalker import canonical_key as canonical
        try:
            key = canonical(key)
        except ValueError:
            raise ValueError("Invalid key") from None
        parts = key.split("+")
        if key in ("ctrl", "alt", "shift") or (key == "meta" and sys.platform == "darwin"):
            raise ValueError("Key not allowed")  # backends need a main key (Win alone opens Start)
        if "meta" in parts and sys.platform != "darwin":
            from . import windwalker_superkey as superkey

            if not superkey.supported():
                raise ValueError("Key not allowed")  # e.g. Wayland: no safe Win/Super path
        return key

    def validate(self, op):
        rt = self.rt()
        if not isinstance(op, dict):
            raise ValueError("Invalid step")
        name = op.get("action")
        if name not in rt.ops:
            raise ValueError("Unknown action")
        if name in ("click", "double_click", "right_click", "label"):
            number(op.get("x"))
            number(op.get("y"))
        if name == "label":
            t = op.get("text")
            if not (
                isinstance(t, str) and t.strip() and t.isprintable() and len(t) <= 120
            ):
                raise ValueError("Invalid screen label")
        if name == "key":
            op["key"] = self.valid_key(op.get("key"))
        if name in ("focus", "open_app") and not (
            isinstance(op.get("text"), str) and 2 <= len(op["text"].strip()) <= 100
        ):
            raise ValueError("Invalid title")
        if name == "type":
            safe_text(op.get("text"))
        if name == "scroll" and op.get("direction") not in ("up", "down"):
            raise ValueError("Invalid direction")

    def guard(self, epoch):
        if self.paused or self.stop.is_set() or self.epoch != epoch:
            raise ValueError("Stopped")

    def settle(self, wid, timeout=1.0, need=2):
        """Wait until wid is the active window for `need` consecutive polls."""
        end, hits = time.monotonic() + timeout, 0
        while time.monotonic() < end:
            try:
                hits = hits + 1 if int(self.rt().xd("getactivewindow")) == wid else 0
            except (ValueError, sp.SubprocessError):
                hits = 0
            if hits >= need:
                return
            time.sleep(0.05)
        raise ValueError("Focus unavailable")

    def focus(self, op, epoch):
        want = op["text"].strip().casefold()
        candidates = [w for w in self.windows() if not self.blocked(w)]
        rows = [w for w in candidates if want in w[9].casefold()]
        if len(rows) == 1 and want != rows[0][9].strip().casefold():
            from .windwalker_tabs import norm
            wid, pid = int(rows[0][0], 16), int(rows[0][2])
            strip = self.strip_tabs(pid, wid, retry=False)
            if any(norm(t.name) == want for t in strip):
                return self.focus_x11_tab(op["text"], rows, epoch)
        if not rows:
            # Resolve generic application requests only against a unique unprotected client.
            app = re.sub(r"[\s_-]+", "", want)
            rows = [w for w in candidates if app in {
                re.sub(r"[\s_-]+", "", part) for part in w[7].casefold().split(".")
            }]
        exact = [w for w in rows if w[9].strip().casefold() == want]
        matches = exact if len(exact) == 1 else rows
        if not matches:
            # Inactive tabs have no window title of their own: resolve the name against the
            # accessible tab strips of visible windows, select exactly one, verify it.
            return self.focus_x11_tab(op["text"], candidates, epoch)
        if len(matches) != 1:
            raise ValueError("Ambiguous window")
        return self.raise_window(int(matches[0][0], 16), int(matches[0][2]), epoch)

    def raise_window(self, wid, pid, epoch):
        self.guard(epoch)
        self.mark(epoch)
        front = getattr(self.b, "bring_to_front", None)
        r = front(pid=pid, window_id=wid) if front else None
        if r is None or not getattr(r, "ok", False):
            self.guard(epoch)  # a slow driver raise may straddle a pause
            self.rt().xd("windowactivate", "--sync", wid)
        self.settle(wid)
        if self.current()[0] != wid:
            raise ValueError("Focus unavailable")
        return wid

    # ----- named tabs (X11) ----------------------------------------------------
    # A spoken tab is a name, not a point. Tab boxes in a strip overlap and strips reorder, so
    # a click that names a tab is re-aimed from a fresh accessibility read at a point inside that
    # tab and clear of its neighbours, and the window title (which follows the active tab) must
    # name it afterwards. Input is sent once; a wrong or unconfirmed outcome is reported, never
    # retried and never returned as screen text.
    def tab_request_for(self, op):
        """``(title, ordinal, spoken)``: the step's own target first, else the user's words."""
        from .windwalker_tabs import tab_request

        request = tab_request(str(op.get("target", "") or ""))
        if any(step.get("action") not in ("label", "clear") for step in getattr(self, "sent", ())):
            return (*request, False) if request else None
        heard = str(getattr(self, "_heard", "") or "")
        # A spoken group narrows the initial switch even if Live drops it.
        match = re.match(r"(?:please )?((?:go to|switch to|select|click) .+? tab in (?:the )?.+? group)"
                         r"(?:[.,;!?]| and | then |$)", heard, re.IGNORECASE)
        if match and (grouped := tab_request(match[1])):
            return (*grouped, request is None)
        if request:
            return (*request, False)
        request = tab_request(heard)
        return (*request, True) if request else None

    def native_strip(self, pid, wid):
        """This window's tabs from a fresh scoped AT-SPI read (tens of ms, versus the driver's
        whole-tree walk), or None when that read cannot prove it is this window's strip."""
        from . import windwalker_atspi as atspi

        if not sys.platform.startswith("linux") or callable(getattr(self, "frontmost", None)):
            return None  # X11 seat only; native backends keep their own readers
        reader = self.__dict__.get("_atspi")
        if reader is None:
            reader = self._atspi = atspi.StripReader()
        row = next((w for w in self.windows() if int(w[0], 16) == int(wid)), None)
        if row is None or row[2] != str(pid):
            return None
        started = time.monotonic()
        try:
            from .windwalker_tabs import title_tabs

            title = self.window_title(wid)
            found = atspi.strip_tabs(reader.read(pid, title), int(wid), int(pid), row[3:7])
            if found and (not title_tabs(title, found) or self.window_title(wid) != title):
                found = None
        except (OSError, ValueError, TypeError, KeyError, sp.SubprocessError):
            found = None
        self.rt().log("tab_read", source="atspi", ms=round(1000 * (time.monotonic() - started), 1),
                      tabs=-1 if found is None else len(found))
        return found

    def strip_tabs(self, pid, wid, retry=True):
        from .windwalker_tabs import som_tabs

        native = self.native_strip(pid, wid)
        if native:
            return native
        for attempt in range(2 if retry else 1):
            try:
                capture = self.recent_ax(pid, wid) if attempt == 0 else None
                capture = capture or self.ax_capture(pid, wid)
                found = som_tabs(getattr(capture, "elements", None) or (), wid, pid)
            except (RuntimeError, OSError, ValueError, TimeoutError):
                return []
            if found:
                return found
            if attempt == 0 and retry:
                time.sleep(0.25)  # a tab tree can be briefly empty right after a switch
        return []

    def window_title(self, wid):
        """The window's own _NET_WM_NAME; wmctrl's title column can carry the host name in front."""
        names = re.findall(r'"((?:[^"\\]|\\.)*)"', self.props(wid).get("_NET_WM_NAME", ""))
        if names:
            return names[0]
        return next((w[9] for w in self.windows() if int(w[0], 16) == wid), "")

    def recent_ax(self, pid, wid, max_age=1.0, *, after=0.0):
        """This step's own pre-input accessibility read (risk check), if under ``max_age`` s old.
        A strip that moves after it is still caught: the outcome is verified by title."""
        last = self.__dict__.get("_ax_last")
        if last and last[0] > after and last[1] == (int(pid), int(wid)) and time.monotonic() - last[0] < max_age:
            return last[2]
        return None

    def title_evidence(self, pid, wid, strip):
        """``(window, title)`` whose title names exactly one tab of ``strip``: the clicked window,
        else the one same-process window that does (popups such as tab previews sit over a strip
        untitled). ``(None, "")`` when no title follows the tabs."""
        from . import windwalker_tabs as tabs

        rows = [(int(w[0], 16), self.window_title(int(w[0], 16))) for w in self.windows() if w[2] == str(pid)]
        named = [r for r in rows if len(tabs.title_tabs(r[1], strip)) == 1]
        own = [r for r in named if r[0] == wid]
        # A different window of this process may coincidentally have the requested title.
        pick = own or [r for r in named if r[0] == self.transient_for(wid)]
        return pick[0] if pick else (None, "")

    def plan_tab_click(self, op, x, y, w):
        """``(x, y, tab, strip)``; ``tab`` is None unless this click switches to a named tab."""
        from . import windwalker_tabs as tabs

        request = self.tab_request_for(op) if op["action"] == "click" and w is not None else None
        if request is None:
            return x, y, None, ()
        title, ordinal, spoken = request
        wid, pid = int(w[0], 16), int(w[2])
        if spoken and not self.near_tab_strip(pid, wid, x, y):
            return x, y, None, ()
        found = self.strip_tabs(pid, wid)
        if not found:
            if tabs.GROUP_SUFFIX.search(title):
                raise ValueError("Tab not found")
            return x, y, None, ()  # no accessible tab strip: the plain point click
        if spoken and not any(t.rect[0] - 12 <= x < t.rect[2] + 12 and t.rect[1] - 12 <= y < t.rect[3] + 12
                              for t in found):
            return x, y, None, ()  # the user's words only re-aim a click already on the strip
        if (not tabs.GROUP_SUFFIX.search(title)
                and not any(step.get("action") not in ("label", "clear") for step in getattr(self, "sent", ()))
                and any(t.rect[0] <= x < t.rect[2] and t.rect[1] <= y < t.rect[3] for t in found)):
            literal = tabs.spoken_switch_title(getattr(self, "_heard", ""))
            named = tabs.tab_request(literal + " tab") if literal else None
            if literal and named and named[1]:
                # "First Aid" can be a literal title. Otherwise speech wins
                # over an omitted or invented position in the model's label.
                title, ordinal = (literal, 0) if any(tabs.norm(t.name) == literal for t in found) else named
        try:
            tab = tabs.resolve(found, title, ordinal, scope="strip")
        except tabs.TabError as exc:
            self.rt().log("tab_resolve", code=exc.code, matches=exc.matches, tabs=len(found))
            if spoken and not ordinal and not tabs.GROUP_SUFFIX.search(title):
                return x, y, None, ()
            raise ValueError("Ambiguous tab" if exc.code == "ambiguous_tab" else "Tab not found") from exc
        point = tabs.clear_point(tab, found)
        row = self.target(*point) if point is not None else None
        if point is None or not row or int(row[0], 16) != wid:
            raise ValueError("Ambiguous target")
        self.rt().log("tab_aim", moved=point != (x, y))
        return point[0], point[1], tab, found

    def near_tab_strip(self, pid, wid, x, y):
        """Cheap pre-filter before an accessibility read: tab strips sit in a window's top band."""
        row = next((w for w in self.windows() if int(w[0], 16) == wid), None)
        if row is None:
            return False
        top, height = int(row[4]), int(row[6])
        return top <= y < top + max(120, height // 6)

    def verify_tab(self, tab, strip, before, wid, epoch, timeout=0.8):
        """After one click: the window title must name ``tab``. Raises "Wrong tab" when it names
        another tab of the strip, "Tab not confirmed" when it never names the target."""
        from . import windwalker_tabs as tabs

        was = tabs.title_tabs(before, strip)
        if wid is None or len(was) != 1:
            self.rt().log("tab_verify", result="no_title_evidence")
            return False  # this window's title does not follow its tabs: outcome stays unverified
        end = time.monotonic() + timeout
        while True:
            named = tabs.title_tabs(self.window_title(wid), strip)
            if len(named) > 1 and tab in named and tab.strip == "atspi" and tab.hwnd == wid:
                # Title identifies the twins, not their ordinal. Never use a cached pre-click tree.
                fresh = self.native_strip(tab.pid, wid) or []
                if tabs.state(fresh, tab, strip) is True:
                    self.rt().log("tab_verify", result="selected")
                    return True
            if named == [tab]:
                self.rt().log("tab_verify", result="selected")
                return True
            if len(named) == 1 and named[0] not in (tab, was[0]):
                self.rt().log("tab_verify", result="wrong_tab")
                raise ValueError("Wrong tab")
            if time.monotonic() >= end:
                self.rt().log("tab_verify", result="unconfirmed", named=len(named))
                raise ValueError("Tab not confirmed")
            self.guard(epoch)
            time.sleep(0.03)

    def focus_x11_tab(self, text, candidates, epoch):
        from . import windwalker_tabs as tabs

        request = tabs.tab_request(text) or (text.strip(), 0)
        found = []
        for w in candidates[:8]:
            self.guard(epoch)
            found += self.strip_tabs(int(w[2]), int(w[0], 16), retry=False)
        hits = tabs.candidates(found, request[0])
        if not hits:
            raise ValueError("No window")
        if len({t.hwnd for t in hits}) != 1:
            raise ValueError("Ambiguous window")
        try:
            tab = tabs.resolve([t for t in found if t.hwnd == hits[0].hwnd], *request, scope="strip")
        except tabs.TabError as exc:
            raise ValueError("Ambiguous window" if exc.code == "ambiguous_tab" else "No window") from exc
        wid, pid = tab.hwnd, tab.pid
        mine = [t for t in found if t.hwnd == wid]
        evidence, before = self.title_evidence(pid, wid, mine)
        if evidence is not None and tabs.title_tabs(before, mine) == [tab]:
            return SelectedTabWindow(self.raise_window(wid, pid, epoch))  # already active
        try:
            was_front = self.current()[0] == wid
        except ValueError:
            was_front = False  # the HUD or another protected surface is in front
        self.raise_window(wid, pid, epoch)
        # Re-read after raising a background window: raising can move or redraw its strip.
        strip = mine if was_front else self.strip_tabs(pid, wid)
        from .windwalker_atspi import after_raise

        now = after_raise(strip, tab, mine)
        if len(now) != 1:
            raise ValueError("Target changed")
        point = tabs.clear_point(now[0], strip)
        row = self.target(*point) if point is not None else None
        if point is None or not row or int(row[0], 16) != wid:
            raise ValueError("Ambiguous target")
        self.guard(epoch)
        self.mark(epoch)
        self.rt().xd("mousemove", point[0], point[1], "click", "1")
        ok = self.verify_tab(now[0], strip, before, evidence, epoch)
        return SelectedTabWindow(wid) if ok else wid

    def menu_owner_at(self, x, y, window):
        # A GTK menu can extend over another client. Its click keeps the
        # editor focused, not the managed window behind the menu.
        if not window or not self.active or int(window[0], 16) == int(self.active):
            return window
        child = x11_child_at(x, y)
        if not child:
            return window
        active, pid = self.current()
        if active != int(self.active):
            raise ValueError("Focus changed")
        for _ in range(4):
            props = self.props(child)
            if props.get("_NET_WM_PID") != str(pid) or props.get("_NET_WM_WINDOW_TYPE") not in (
                "_NET_WM_WINDOW_TYPE_POPUP_MENU", "_NET_WM_WINDOW_TYPE_DROPDOWN_MENU"
            ):
                break
            owner = re.search(r"0x[0-9a-fA-F]+", props.get("WM_TRANSIENT_FOR", ""))
            child = int(owner.group(), 16) if owner else None
            if child == active:
                return self.describe(active)
            if not child:
                break
        return window

    def click(self, op, epoch, name):
        self.fresh()
        self.grab()
        if self.changed(op):
            raise ValueError("Target changed")
        x, y = self.point(op, self.size)
        if not any(
            left <= x < left + width and top <= y < top + height
            for width, height, left, top in self.layout[1]
        ):
            raise ValueError("Outside active displays")
        w = self.target(x, y)
        if w is not None and self.blocked(w):
            raise ValueError("Protected control")
        w = self.menu_owner_at(x, y, w)
        x, y, tab, strip = self.plan_tab_click(op, x, y, w)
        target_id = int(w[0], 16) if w else None
        evidence, before = self.title_evidence(w[2], target_id, strip) if tab is not None and w else (None, "")
        parent = self.transient_for(target_id) if target_id else None
        if tab is not None and evidence is not None:
            from .windwalker_tabs import title_tabs
            if title_tabs(before, strip) == [tab] and self.current()[0] == evidence:
                self.guard(epoch)
                return SelectedTabWindow(evidence)
        if self.display_layout() != self.layout:
            raise ValueError("Display changed")
        self.guard(epoch)
        self.mark(epoch)
        self.rt().xd(
            "mousemove",
            x,
            y,
            "click",
            "--repeat",
            2 if name == "double_click" else 1,
            "3" if name == "right_click" else "1",
        )
        # A click can be eaten by another app's open menu or grab (it only dismisses that
        # menu). Then focus stays in the other app and later keys of this batch would be
        # typed there. Require focus to reach the clicked app (or its own dialog) first.
        end = time.monotonic() + 0.6
        while True:
            time.sleep(0.08)
            wid, pid = self.current()  # a click that raised a protected surface stops the batch
            if w is None or (str(pid) == w[2] and (
                wid in (target_id, parent) or self.transient_for(wid) == target_id
            )):
                if tab is not None and self.verify_tab(tab, strip, before, evidence, epoch):
                    return SelectedTabWindow(wid)
                return wid
            if time.monotonic() >= end:
                raise ValueError(
                    "Click did not reach the target window; another window kept focus. Observe and retry"
                )

    def type_input(self, text, fg, wid, pid, epoch):
        if self.win32_native():
            from .windwalker_win32 import replace_selection, type_unicode

            if replace_selection(wid, pid, text, lambda: self.guard(epoch)):
                return type("Sent", (), {"ok": True})()
            if self.current() != (wid, pid):
                raise ValueError("Focus changed")
            # Unicode key events to the verified foreground window: no driver window lookup.
            type_unicode(wid, pid, text, lambda: self.guard(epoch))
            return type("Sent", (), {"ok": True})()
        started = time.monotonic()
        r = self.b.type_text(text, **fg)
        if (
            getattr(r, "ok", False)
            and sys.platform.startswith("linux")
            and not callable(getattr(self, "frontmost", None))
        ):
            # The driver returns once the events are queued; a long string can still be
            # backlogged in the app, which then drops the next shortcut (Ctrl+S). Wait for
            # the target to answer a _NET_WM_PING, which it handles only after every input
            # event queued before it. Never resend: the text was already delivered.
            remaining = typing_timeout(text) - TYPE_DRAIN_RESERVE_S - (time.monotonic() - started)
            if not self.input_drained(wid, epoch, remaining):
                raise ValueError("Typing not confirmed")
            if self.current() != (wid, pid):
                raise ValueError("Focus changed")
        return r

    def input_drained(self, wid, epoch, timeout):
        """True once ``wid`` processed all prior input; True when it cannot be asked.

        Toolkits answer a ping when they read it, which can be ahead of key events they
        have read but not yet dispatched; only a prompt answer shows the backlog is gone.
        """
        end = time.monotonic() + timeout
        while True:
            self.guard(epoch)
            left = end - time.monotonic()
            if left <= 0:
                return False
            took = x11_ping(wid, left, lambda: self.guard(epoch))
            if took is None:
                return True
            if took is False:
                return False
            if took < TYPE_QUIET_S:
                return True

    def press(self, key, fg, wid=None, pid=None, epoch=None):
        """Win/Super chords go through the guarded native helper; the rest via TryCUA.

        Windows (native backend): every chord the fixed VK tables express goes straight to the
        verified foreground window, as the driver's foreground mode would, minus its UIA window
        lookup, which can miss a live HWND (``No window with window_id``) after ~1.7 s.
        """
        from . import windwalker_superkey as superkey

        if wid is not None and self.win32_native():
            from .windwalker_win32 import send_chord

            try:
                vks = superkey.win_vks(key)
            except (ValueError, KeyError):
                vks = None  # outside the fixed tables: the driver route below
            if vks:
                send_chord(wid, pid, vks, lambda: self.guard(epoch))
                return type("Sent", (), {"ok": True})()
        if superkey.needs_native(key):
            superkey.send(key)
            return type("Sent", (), {"ok": True})()
        return self.b.key(key, **fg)

    def win32_native(self):
        return sys.platform == "win32" and callable(getattr(self, "frontmost", None))

    def arm_target(self, wid, pid):
        """Point the driver's sticky target at the verified window for keyboard/scroll input.

        An exact pid+window capture only records that pair (no lookup, no check), so a
        screenshot per step bought latency and a failure mode: Windows batches were refused
        after earlier steps had landed when the driver could not screenshot a live HWND.
        Verification stays with current()/accept_active() around dispatch.
        """
        arm = getattr(self.b, "_set_active_target", None)
        if callable(arm):
            arm({"pid": int(pid), "window_id": int(wid), "app_name": "", "title": "",
                 "z_index": 0, "off_screen": False})
        else:
            self.b.capture(mode="vision", pid=pid, window_id=wid)

    def ax_capture(self, pid, wid):
        """AX capture for optional probes; a window the driver just said it cannot resolve is
        not re-asked for AX_MISS_TTL_S (each miss costs ~1.7 s). Raises RuntimeError on a miss,
        which every caller already treats as "no accessibility data"."""
        misses = self.__dict__.setdefault("_ax_miss", {})
        key = (int(pid), int(wid))
        if time.monotonic() - misses.get(key, float("-inf")) < AX_MISS_TTL_S:
            raise RuntimeError("cua-driver window unknown")
        try:
            result = self.b.capture(mode="ax", pid=pid, window_id=wid)
        except RuntimeError as e:
            if "no window with window_id" in str(e).casefold():
                misses[key] = time.monotonic()
            raise
        self._ax_last = (time.monotonic(), key, result)
        return result

    def act(self, op, epoch):
        rt = self.rt()
        self.guard(epoch)
        self.validate(op)
        name = op["action"]
        t = time.monotonic()
        if name in ("label", "clear"):
            raise ValueError("Annotations are not input")
        if getattr(self, "approval_pending", False):
            raise ValueError("Approval pending")
        selected = None
        if name in ("focus", "open_app"):
            self.expected_parent = None
            selected = self.focus(op, epoch)
            self.expected = str(selected)
        elif name in ("click", "double_click", "right_click"):
            self.expected_parent = None
            selected = self.click(op, epoch, name)
            self.expected = str(selected)
        else:
            wid, pid = self.current()
            self.accept_active(wid)
            if str(wid) != str(self.expected):
                self.expected_parent, self.expected = int(self.expected), str(wid)
            if name in ("type", "key") and not direct_mode():
                self.embedded_terminal(wid, pid)
            document = getattr(self, "quality_document", None)
            if document and document[0] == epoch and name in ("type", "key"):
                from .windwalker_quality import changed_before_input
                # Full-screen capture replaces the driver's sticky target.
                # Always finish this check before arming the verified window.
                if changed_before_input(self, document):
                    raise ValueError("Document changed before input")
            self.arm_target(wid, pid)
            self.guard(epoch)
            if self.current() != (wid, pid):
                raise ValueError("Focus changed")
            fg = {"delivery_mode": "foreground"}
            self.mark(epoch)
            if name == "type":
                r = self.type_input(op["text"], fg, wid, pid, epoch)
            elif name == "key":
                r = self.press(op["key"], fg, wid, pid, epoch)
            else:
                r = self.b.scroll(direction=op["direction"], amount=3, **fg)
            if not getattr(r, "ok", False) and not (
                name == "key" and self.opened_own_dialog(r, wid, pid)
            ):
                raise ValueError("Input unavailable")
        rt.log("dispatch", action=name, ms=round(1000 * (time.monotonic() - t), 1))
        return selected

    def opened_own_dialog(self, r, wid, pid, timeout=0.5):
        """A shortcut that opened the target's own dialog was delivered, not failed.

        The driver reports the chord as sent but fails because it could not hand focus
        back to the target: a dialog owned by that window (Ctrl+Shift+N "New Folder",
        Ctrl+H "Replace") took it. Accept only that exact report, and only when the new
        active window is an unprotected transient of the target in the same process.
        """
        message = str(getattr(r, "message", "") or "").casefold()
        if callable(getattr(self, "frontmost", None)) or not (
            "input was sent" in message and "focus could not be restored" in message
        ):
            return False  # X11 window model only; native backends keep the plain failure
        end = time.monotonic() + timeout
        while True:
            try:
                active = int(self.rt().xd("getactivewindow"))
                owner = self.transient_for(active)
            except (ValueError, OSError, sp.SubprocessError):
                active = owner = None
            if active is not None and active != wid and owner == wid:
                break
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)
        # Re-check through current(): protected or cross-process dialogs still refuse.
        return self.current() == (active, pid)
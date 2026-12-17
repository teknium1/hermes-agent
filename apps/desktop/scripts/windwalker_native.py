"""Portable (macOS / Windows) desktop backend for Windwalker via the shared TryCUA driver.

``NativeScreen(DesktopScreen)`` overrides only the X11-specific primitives of
``windwalker_screen.DesktopScreen`` (window model, ``current``, ``grab``, ``private_frame``, ``settle``,
``focus``, ``click``, ``act``); frame freshness, label masking, ``changed``, ``validate``, ``guard`` and
``video`` stay shared. Host contract is DesktopScreen's: self.b (started TryCUA backend), self.lock,
self.paused, self.epoch, self.stop, self.recent, self.active, self.expected, self.frame, self.live,
self.send(), self.pause(), optional self.approval_pending. Windows are dicts from TryCUA
``list_windows`` (app_name, pid, window_id, title, z_index, off_screen), not wmctrl rows.

Nothing here enables the path; launch must call ``preflight()`` and refuse when ``supported`` is False.
windwalker / tools.computer_use are imported lazily (no cycles, no import-time side effects).

Deliberate limits (reported by ``preflight`` as gaps):
- TryCUA ``list_windows`` carries no window rectangles, so coordinates cannot be hit-tested against
  windows. Clicks are resolved to exactly one accessibility element of the focused window; a click
  that hits zero or several unrelated elements is refused instead of guessed.
- Sensitive windows (credential / security prompts, password managers) cannot be redacted without
  rectangles, so sharing pauses while one is on screen.
- The HUD and its labels float above every app, so z-order alone never says which window has keyboard
  focus. The OS foreground app (``lsappinfo`` / ``GetForegroundWindow``) decides; when the HUD itself
  has focus, or focus cannot be read while a Hermes window floats on top, input is refused.
"""

from __future__ import annotations

import base64
import io
import os
import re
import subprocess as sp
import sys
import time
from typing import Any, Optional

from .windwalker_intent import EntryClick, direct_mode
from .windwalker_screen import DesktopScreen, terminal_control

# Interaction is refused on these (terminals, shells, the HUD itself, OS security surfaces).
PROTECTED = re.compile(
    r"terminal|xterm|konsole|iterm|warp|alacritty|kitty|wezterm|powershell|pwsh|cmd\.exe|"
    r"command prompt|windowsterminal|conhost|password|passwort|polkit|authentication|keyring|"
    r"pinentry|sudo(?:edit|ers|askpass)?(?![a-z])|keychain|1password|bitwarden|lastpass|dashlane|keepass|securityagent|"
    r"coreautha|loginwindow|consent\.exe|credentialuibroker|logonui|user account control|"
    r"windows security|system settings|system preferences",
    re.IGNORECASE,
)
# Hermes surfaces by identity: its app name, or a window title Hermes itself sets ("Hermes",
# "Hermes — quick check", "Hermes Agent - Dashboard"). A document or tab that merely mentions
# hermes in a document name or repository path is an ordinary window.
HERMES_APP = re.compile(r"^hermes\b", re.IGNORECASE)
HERMES_TITLE = re.compile(r"^\s*hermes(?:\s+agent)?(?:$|\s*[—–:|-]\s|\s+update\b)", re.IGNORECASE)

# Frames are not shared while one of these is visible anywhere on screen.
SENSITIVE = re.compile(
    r"password|passwort|keychain|1password|bitwarden|lastpass|dashlane|keepass|securityagent|"
    r"coreautha|credentialuibroker|consent\.exe|logonui|user account control|windows security|"
    r"pinentry|authentication|sign in to|two-factor|2fa|one-time code",
    re.IGNORECASE,
)

# Canonical Windwalker chords (see windwalker.canonical_key) -> TryCUA combo per
# platform. "ctrl" is the portable primary modifier (Cmd on macOS); "meta" is
# the Win/Super key on Windows/Linux and Control on macOS.
_BASE_KEYS = {
    "ctrl+Page_Down": "ctrl+pagedown",
    "ctrl+Page_Up": "ctrl+pageup",
}
_MAC_OVERRIDES = {
    "ctrl+y": "cmd+shift+z",  # macOS redo
    "ctrl+Page_Down": "ctrl+tab",  # next tab
    "ctrl+Page_Up": "ctrl+shift+tab",
    "ctrl+home": "cmd+up",
    "ctrl+end": "cmd+down",
    "home": "cmd+left",  # line start in text fields
    "end": "cmd+right",
    "backspace": "delete",  # macOS names the backspace key Delete
    "delete": "forwarddelete",
}
_MAC_MODIFIERS = {"ctrl": "cmd", "alt": "option", "shift": "shift", "meta": "ctrl"}
_MAC_KEYS = {"backspace": "delete", "delete": "forwarddelete"}


def translate_key(key: str, platform: Optional[str] = None) -> str:
    """Translate one canonical chord for the input backend; refuse what it cannot express."""
    from .windwalker import MODIFIERS, canonical_key

    platform = platform or sys.platform
    if not isinstance(key, str) or canonical_key(key) != key:
        raise ValueError("Unsupported key")  # only canonical spellings are delivered
    if key in MODIFIERS:
        raise ValueError("Unsupported key")  # TryCUA needs a main key
    if platform == "darwin":
        if key in _MAC_OVERRIDES:
            return _MAC_OVERRIDES[key]
        *mods, main = key.split("+")
        return "+".join([_MAC_MODIFIERS[m] for m in mods] + [_MAC_KEYS.get(main, main)])
    if "meta" in key.split("+"):
        raise ValueError("Unsupported key")  # TryCUA has no Win/Super modifier here
    return _BASE_KEYS.get(key, key)


def _owner_pid() -> Optional[int]:
    try:
        return int(os.environ["HUD_OWNER_PID"])
    except (KeyError, ValueError):
        return None


def _text(w: dict[str, Any]) -> str:
    return f"{w.get('app_name', '')} {w.get('title', '')}"


def is_hermes(w: dict[str, Any]) -> bool:
    return bool(
        HERMES_APP.search(str(w.get("app_name", "")).strip())
        or HERMES_TITLE.search(str(w.get("title", "")))
    )


def is_protected(w: dict[str, Any], owner: Optional[int] = None) -> bool:
    owner = _owner_pid() if owner is None else owner
    return (
        (owner is not None and w.get("pid") == owner)
        or is_hermes(w)
        or bool(PROTECTED.search(_text(w)))
    )


def _focused_mac() -> Optional[dict[str, int]]:
    # LaunchServices front app; NSWorkspace needs a run loop this worker does not have.
    asn = sp.run(["lsappinfo", "front"], capture_output=True, encoding="utf-8",
                 timeout=2, check=False, stdin=sp.DEVNULL).stdout.strip()
    if not asn:
        return None
    out = sp.run(["lsappinfo", "info", "-only", "pid", asn], capture_output=True,
                 encoding="utf-8", timeout=2, check=False, stdin=sp.DEVNULL).stdout
    m = re.search(r'"?pid"?\s*=\s*(\d+)', out)
    return {"pid": int(m.group(1))} if m and int(m.group(1)) > 0 else None


def _focused_win() -> Optional[dict[str, int]]:
    import ctypes as c
    from ctypes import wintypes as wt

    if sys.platform != "win32":
        return None
    user32 = c.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, c.POINTER(wt.DWORD)]
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None  # secure desktop / switching: unknown
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
    return {"pid": int(pid.value), "window_id": int(hwnd)} if pid.value else None


def focused_app(platform: Optional[str] = None) -> Optional[dict[str, int]]:
    """OS keyboard-focus owner ``{"pid", ["window_id"]}``, or None when it cannot be read."""
    platform = platform or sys.platform
    probe = {"darwin": _focused_mac, "win32": _focused_win}.get(platform)
    if probe is None:
        return None
    try:
        return probe()
    except (OSError, ValueError, AttributeError, sp.SubprocessError):
        return None


def is_sensitive(w: dict[str, Any]) -> bool:
    return not w.get("off_screen") and bool(SENSITIVE.search(_text(w)))


def _size_from(out: dict[str, Any]) -> Optional[tuple[int, int]]:
    for src in (out.get("structuredContent"), out.get("data"), out):
        if isinstance(src, dict):
            w, h = (
                src.get("width", src.get("screen_width")),
                src.get("height", src.get("screen_height")),
            )
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                return w, h
        if isinstance(src, str) and (
            m := re.search(r"(\d{3,5})\s*[x×,]\s*(\d{3,5})", src)
        ):
            return int(m.group(1)), int(m.group(2))
    return None


def preflight(
    backend: Any,
    platform: Optional[str] = None,
    env: Optional[dict[str, str]] = None,
    status: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Exact capabilities and gaps of the native lane on this host. ``supported`` False means: do not launch.

    ``status`` is ``tools.computer_use.permissions.computer_use_status()`` output (looked up when None on macOS).
    """
    platform = platform or sys.platform
    env = dict(os.environ if env is None else env)
    session = getattr(backend, "_session", None)

    def has(name):
        return bool(session and session._has_tool(name))

    discovered = bool(session and getattr(session, "capabilities_discovered", False))

    def fg(tool):
        return bool(session and session.supports_input_property(tool, "delivery_mode"))

    caps = {
        "platform": platform,
        "tools_discovered": discovered,
        "full_screen_capture": has("get_desktop_state"),
        "window_list": has("list_windows"),
        "window_rects": False,  # list_windows exposes no geometry
        "element_click": has("click") and has("get_window_state"),
        # Windows only: desktop-scope physical point clicks, guarded by native Win32 geometry/focus.
        "coordinate_click": platform == "win32" and has("click") and bool(
            session and session.supports_input_property("click", "scope")
        ),
        "focus": has("bring_to_front"),
        "foreground_type": fg("type_text"),
        "foreground_key": fg("press_key") or fg("hotkey") or fg("key"),
        "foreground_scroll": fg("scroll"),
        "screen_size": has("get_screen_size"),
        "privacy_redaction": False,  # pauses instead
    }
    gaps = [
        "No window rectangles from TryCUA: clicks resolve to one accessibility element in the focused window; "
        "raw coordinate clicks and clicks into unfocused windows are refused.",
        "Sensitive windows cannot be redacted; desktop sharing pauses while one is visible.",
        "Element bounds are assumed to be in get_screen_size coordinates; needs per-OS host QA (HiDPI, multi-monitor).",
        "Only the primary display is captured.",
    ]
    reason = None
    if platform == "darwin":
        if status is None:
            from tools.computer_use.permissions import computer_use_status

            status = computer_use_status()
        caps["accessibility"] = status.get("accessibility")
        caps["screen_recording"] = status.get("screen_recording")
        if status.get("ready") is not True:
            reason = _mac_grant_reason(status)
    elif platform == "win32":
        if caps["coordinate_click"]:
            gaps[0] = (
                "Clicks are physical screen points (no accessibility element required) and refuse unless the "
                "point's top-level window is the focused, expected window at the frame's geometry."
            )
        if status is not None and status.get("ready") is not True:
            reason = (
                "cua-driver doctor reports the driver is not ready; run `hermes computer-use doctor`"
                if status.get("ready") is False
                else "cua-driver health could not be confirmed; run `hermes computer-use doctor`"
            )
        gaps.append(
            "Elevated (admin) windows and UAC secure desktop are unreachable from a normal-integrity driver."
        )
    elif platform.startswith("linux"):
        wayland = env.get("WAYLAND_DISPLAY") and (
            env.get("XDG_SESSION_TYPE") == "wayland" or not env.get("DISPLAY")
        )
        if not wayland:
            reason = "X11 sessions use the X11 DesktopScreen backend"
        elif (
            env.get("CUA_DRIVER_RS_ENABLE_WAYLAND") != "1"
            or not caps["full_screen_capture"]
        ):
            reason = "native Wayland needs TryCUA compositor capture (computer_use.native_wayland + get_desktop_state)"
        elif _wayland_front_unknown(backend):
            # Every key, type and focus step would refuse "Frontmost window unknown";
            # say so before a billable session starts rather than after.
            reason = "This Wayland desktop does not report which window is in front"
        else:
            gaps.append(
                "Native Wayland focus/stacking is compositor-defined; frontmost window may be unknown."
            )
    else:
        reason = f"unsupported platform {platform}"
    if reason is None:
        missing = [
            k
            for k in (
                "full_screen_capture",
                "window_list",
                "element_click",
                "focus",
                "screen_size",
                "foreground_type",
                "foreground_key",
                "foreground_scroll",
            )
            if not caps[k]
        ]
        if not discovered:
            reason = "cua-driver tool list unavailable"
        elif missing:
            reason = "cua-driver lacks: " + ", ".join(missing)
    return {
        "supported": reason is None,
        "reason": reason,
        "capabilities": caps,
        "gaps": gaps,
    }


def _wayland_front_unknown(backend: Any) -> bool:
    """Linux has no focus probe (``focused_app``), so NativeScreen.frontmost needs a
    distinct z_index among visible windows. True only when windows exist and all tie."""
    listing = getattr(backend, "list_windows", None)
    if not callable(listing):
        return False
    try:
        rows = [w for w in listing() if not w.get("off_screen") and str(w.get("title", "")).strip()]
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return False  # the session's own refusals still apply per step
    return len(rows) > 1 and len({w.get("z_index") or 0 for w in rows}) == 1


def _mac_grant_reason(status: dict[str, Any]) -> str:
    """Name exactly which macOS grant is missing or unconfirmed; never guess from ``ready`` alone."""
    names = {"accessibility": "Accessibility", "screen_recording": "Screen Recording"}
    missing = [n for k, n in names.items() if status.get(k) is False]
    unknown = [n for k, n in names.items() if status.get(k) is None]
    if not status.get("installed", True):
        return "cua-driver is not installed; run `hermes computer-use install`"
    if missing:
        return (
            " and ".join(missing)
            + " not granted to CuaDriver: open System Settings > Privacy & Security, allow it, then restart Live"
        )
    if unknown:
        detail = f" ({status['error']})" if status.get("error") else ""
        return (
            "Could not confirm the macOS "
            + " and ".join(unknown)
            + f" grant{detail}; run `hermes computer-use permissions` and retry"
        )
    return "macOS Accessibility and Screen Recording grants are required"


def _mac_window_origin(wid):
    # AX bounds are global points; TryCUA's pixel route expects window-local points.
    import ctypes as c

    cg = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ptr = c.c_void_p
    cg.CGWindowListCopyWindowInfo.argtypes = [c.c_uint32, c.c_uint32]
    cg.CGWindowListCopyWindowInfo.restype = ptr
    cf.CFArrayGetValueAtIndex.argtypes = [ptr, c.c_long]
    cf.CFArrayGetValueAtIndex.restype = ptr
    cf.CFArrayGetCount.argtypes = [ptr]
    cf.CFArrayGetCount.restype = c.c_long
    cf.CFDictionaryGetValue.argtypes = [ptr, ptr]
    cf.CFDictionaryGetValue.restype = ptr
    cf.CFRelease.argtypes = [ptr]
    cf.CFRelease.restype = None
    cg.CGRectMakeWithDictionaryRepresentation.argtypes = [ptr, ptr]
    cg.CGRectMakeWithDictionaryRepresentation.restype = c.c_bool
    windows = cg.CGWindowListCopyWindowInfo(8, wid)
    if not windows:
        raise ValueError("Missing window")
    try:
        if cf.CFArrayGetCount(windows) != 1:
            raise ValueError("Missing window")
        info = cf.CFArrayGetValueAtIndex(windows, 0)
        rect = (c.c_double * 4)()
        bounds = cf.CFDictionaryGetValue(info, ptr.in_dll(cg, "kCGWindowBounds"))
        if not bounds or not cg.CGRectMakeWithDictionaryRepresentation(bounds, rect):
            raise ValueError("Missing bounds")
        return tuple(rect)
    finally:
        cf.CFRelease(windows)


def _fast_capture():
    """Primary-display pixels without the driver round trip (Windows GDI), else None."""
    if sys.platform != "win32":
        return None
    from .windwalker_win32 import primary_capture

    return primary_capture()


def _fast_size() -> Optional[tuple[int, int]]:
    if sys.platform != "win32":
        return None
    from .windwalker_win32 import primary_size

    return primary_size()


def _window_snapshot():
    """``(primary_size, rows)`` with physical window extents (Windows), else None.

    Rows are every visible, non-minimized top-level window with ``bounds``/``framed``/
    ``root_owner`` from ``desktop_windows(geometry=True)``. Raises OSError on a partial walk."""
    if sys.platform != "win32":
        return None
    from .windwalker_win32 import desktop_windows, primary_size

    return primary_size(), desktop_windows(geometry=True)


def _outside(bounds, primary) -> bool:
    """True when ``(l, t, r, b)`` shares no pixel with the primary display ``(0, 0, w, h)``."""
    left, top, right, bottom = bounds
    return right <= 0 or bottom <= 0 or left >= primary[0] or top >= primary[1]


class NativeScreen(DesktopScreen):
    """macOS/Windows (and opted-in native Wayland) overrides of DesktopScreen's X11 primitives."""

    native_size: Optional[tuple[int, int]] = (
        None  # logical desktop size == element-bounds space
    )

    # ----- window model ---------------------------------------------------
    def windows(self) -> list[dict[str, Any]]:
        if sys.platform == "win32" and self.runtime is None:
            from .windwalker_win32 import desktop_windows

            try:
                return desktop_windows()
            except OSError:
                pass  # Fall back to the full driver walk, never a partial window list.
        return list(self.b.list_windows())

    def visible(self) -> list[dict[str, Any]]:
        """On-screen windows, frontmost first (TryCUA sorts by z_index descending)."""
        return [w for w in self.windows() if not w.get("off_screen")]

    def blocked(self, w: dict[str, Any]) -> bool:
        return bool(
            str(w.get("pid")) == self.owner()
            or not w.get("pid")
            or (not direct_mode() and (not str(w.get("title", "")).strip() or is_protected(w, int(self.owner()))))
            or SENSITIVE.search(_text(w))
        )

    def sensitive(self, w: dict[str, Any]) -> bool:
        # Without rectangles nothing can be blacked out: terminals and other Hermes instances hold
        # sharing. Our own HUD/main window (owner pid) is visible in frames by design.
        return bool(
            SENSITIVE.search(_text(w))
            or (
                not direct_mode() and str(w.get("pid")) != self.owner()
                and (PROTECTED.search(_text(w)) or is_hermes(w))
            )
        )

    def sensitive_name(self) -> str:
        """App name (never the title, which can carry secrets) of the first window holding sharing."""
        for w in self.visible():
            if self.sensitive(w):
                return str(w.get("app_name") or "").strip()[:40] or "A sensitive window"
        return ""

    def target(self, x, y):
        raise ValueError(
            "Window geometry unavailable"
        )  # TryCUA exposes no window rects; see click()

    def focused(self) -> Optional[dict[str, int]]:
        return focused_app()

    def frontmost(self) -> dict[str, Any]:
        """The window that has keyboard focus. The HUD and labels float above it and are skipped
        in z-order, but if the OS says Hermes owns focus, input would land in the HUD: refuse."""
        from tools.computer_use.cua_backend_capture import _is_cua_driver_self_window

        owner = self.owner()
        for attempt in range(2):
            rows = [w for w in self.visible() if not _is_cua_driver_self_window(w)]
            ours = [w for w in rows if str(w.get("pid")) == owner]
            rows = [w for w in rows if str(w.get("pid")) != owner]
            focus = self.focused()
            if focus is None or focus.get("window_id") is None:
                break
            if str(focus["pid"]) == owner:
                raise ValueError("Protected window: Hermes has focus, click the app to use")
            # The OS names the exact foreground window (Windows HWND + pid). Never substitute
            # a same-process sibling for it; a snapshot that lags gets one fresh re-read.
            exact = [w for w in rows if w.get("window_id") == focus["window_id"] and w.get("pid") == focus["pid"]]
            if exact:
                return exact[0]
            if attempt:
                raise ValueError("Focus changed")
        if focus is not None:
            if str(focus["pid"]) == owner:
                raise ValueError("Protected window: Hermes has focus, click the app to use")
            rows = [w for w in rows if w.get("pid") == focus["pid"]]  # pid-only focus (macOS)
        elif ours and (not rows or ours[0].get("z_index", 0) >= rows[0].get("z_index", 0)):
            # A Hermes window is on top and focus is unreadable: it may own the keyboard.
            raise ValueError("Protected window: focused window unknown while Hermes is on top")
        if not rows:
            raise ValueError("No window")
        if len(rows) > 1 and rows[1].get("z_index") == rows[0].get("z_index"):
            raise ValueError(
                "Frontmost window unknown"
            )  # no stacking information: never guess
        return rows[0]

    def current(self) -> tuple[int, int]:
        row = self.frontmost()
        if self.blocked(row):
            raise ValueError("Protected window")
        return int(row["window_id"]), int(row["pid"])

    def accept_active(self, wid: int) -> None:
        """No transient-for on TryCUA: accept only the expected window or a same-pid window of it."""
        exp = (
            int(self.expected)
            if str(getattr(self, "expected", "") or "").isdigit()
            else None
        )
        if exp is None:
            raise ValueError("No expected window")
        if wid in (exp, getattr(self, "expected_parent", None)):
            return
        rows = {int(w["window_id"]): w for w in self.visible()}
        if wid in rows and exp in rows and rows[wid]["pid"] == rows[exp]["pid"]:
            focus = self.focused()
            if focus is not None and focus.get("window_id") is None and focus.get("pid") == rows[wid]["pid"]:
                return  # pid-only focus (macOS): same-app dialog/sheet
            # Exact-handle focus (Windows): a same-process sibling document is another
            # destination. Accept only a window verifiably owned by the expected one.
            owner = self.root_owner(wid)
            if owner is not None and owner in (exp, getattr(self, "expected_parent", None)):
                return
        raise ValueError("Focus changed before input")

    @staticmethod
    def root_owner(wid: int) -> Optional[int]:
        """GA_ROOTOWNER of a top-level window on Windows; None when it cannot be verified."""
        if sys.platform != "win32":
            return None
        import ctypes as c
        from ctypes import wintypes as wt

        try:
            user = c.WinDLL("user32", use_last_error=True)
            user.GetAncestor.restype = wt.HWND
            user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
            owner = user.GetAncestor(wt.HWND(int(wid)), 3)  # GA_ROOTOWNER
        except (OSError, AttributeError, ValueError):
            return None
        return int(owner) if owner and int(owner) != int(wid) else None

    # ----- frames ---------------------------------------------------------
    def screen_size(self) -> tuple[int, int]:
        size = _size_from(self.b.call_tool("get_screen_size", {}, timeout=5.0))
        if not size:
            raise ValueError("Screen size unavailable")
        return size

    def fast_pixels(self):
        """``(image, size)`` from the OS primary-display fast path, or None to use the driver.

        The driver's whole-screen capture PNG-encodes the full 4K frame, base64s it over IPC and is
        decoded here again (500-700 ms on Windows). GDI hands over the same composited physical
        pixels in one copy. Its size must equal the driver's ``get_screen_size`` (the click and
        element space) once; any disagreement disables the fast path for this session."""
        if getattr(self, "_fast_off", False) or os.environ.get("HUD_WINDWALKER_GDI_CAPTURE") == "0":
            return None
        try:
            im = _fast_capture()
        except (OSError, ValueError, AttributeError):
            return None  # secure desktop, disconnected session: this frame comes from the driver
        if im is None:
            return None
        if getattr(self, "_fast_verified", None) != im.size:
            logical = self.screen_size()
            if logical != im.size:
                self._fast_off = True
                return None
            self._fast_verified = im.size
        return im, im.size

    def display_size(self) -> tuple[int, int]:
        """Current display size in driver space; local and cheap once the fast path is verified."""
        verified = getattr(self, "_fast_verified", None)
        if verified is not None and not getattr(self, "_fast_off", False):
            try:
                size = _fast_size()
            except (OSError, ValueError, AttributeError):
                size = None
            if size is not None:
                return size
        return self.screen_size()

    def grab(self, fast=None, *, encode=True) -> str:
        """Capture and encode a frame; ``fast`` is an already-read ``fast_pixels()`` result."""
        from PIL import Image

        if fast is None:
            fast = self.fast_pixels()
        if fast is not None:
            im, logical = fast
        else:
            c = self.b.capture(mode="vision", app="screen")
            if not c.png_b64:
                raise ValueError("Capture unavailable")
            im = Image.open(io.BytesIO(base64.b64decode(c.png_b64))).convert("RGB")
            logical = self.screen_size()
        if self.native_size is not None and logical != self.native_size:
            raise ValueError("Display changed")
        # HiDPI screenshots are allowed, but must keep the logical aspect ratio (else another display / layout).
        if abs(im.size[0] * logical[1] - im.size[1] * logical[0]) > 2 * max(logical):
            raise ValueError("Display changed")
        self.native_size, self.size = logical, im.size
        from .windwalker_screen import FRAME_BOX

        self.native_last = None
        if im.width > FRAME_BOX[0] or im.height > FRAME_BOX[1]:
            self.native_last = im
            im = im.copy()
        im.thumbnail(FRAME_BOX)
        self.last = im.copy()
        self._grabbed_at = time.monotonic()
        if not encode:
            return ""
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return base64.b64encode(buf.getvalue()).decode()

    # A driver full-screen capture costs 500-700 ms at 4K on Windows (the GDI fast path avoids
    # most of it). refresh_target grabs right before every batch click, so the click reuses that
    # grab when no input happened since.
    GRAB_REUSE_S = 1.5

    def recent_grab(self) -> None:
        """Ensure a post-input grab; reuse a just-taken one but always re-check the display size."""
        at = getattr(self, "_grabbed_at", None)
        if at is None or at <= getattr(self, "acted_at", 0.0) or time.monotonic() - at > self.GRAB_REUSE_S:
            self.grab()
            return
        if self.display_size() != self.native_size:
            raise ValueError("Display changed")

    def off_primary_snapshot(self):
        """Proof that every sensitive window lies wholly outside the primary display, or None.

        Only meaningful for a GDI primary-display frame: the driver's whole-screen capture is
        not known to stop at the primary display, so it never earns this exemption. Returns a
        comparable value (primary size plus every visible HWND, its pid, its physical extent
        and whether it holds sharing); the caller takes one before and one after the capture
        and shares the frame only when both are equal. Sensitivity spreads to every visible
        window of a sensitive process and to windows a sensitive window owns, so a popup,
        tooltip or dialog of a password manager on the primary display still holds sharing.
        Opacity is never consulted: a covered, transparent or layered window counts by extent.
        """
        if getattr(self, "_fast_off", False) or os.environ.get("HUD_WINDWALKER_GDI_CAPTURE") == "0":
            return None
        try:
            snap = _window_snapshot()
            listed = self.visible()
        except (OSError, ValueError):
            return None
        if snap is None:
            return None
        primary, rows = snap
        primary = tuple(int(v) for v in primary)
        if len(primary) != 2 or min(primary) <= 0 or not rows:
            return None
        by_id = {int(r["window_id"]): r for r in rows}
        if len(by_id) != len(rows):
            return None
        held = {wid for wid, r in by_id.items() if self.sensitive(r)}
        for w in listed:  # the window list the hold decision uses (driver or Win32)
            if not self.sensitive(w):
                continue
            try:
                wid, pid = int(w["window_id"]), int(w["pid"])
            except (KeyError, TypeError, ValueError):
                return None  # unlocatable sensitive window: never exempt
            row = by_id.get(wid)
            if row is None or int(row["pid"]) != pid:
                return None
            held.add(wid)
        pids = {int(by_id[wid]["pid"]) for wid in held}
        held |= {wid for wid, r in by_id.items() if int(r["pid"]) in pids or int(r["root_owner"]) in held}
        entries = []
        for wid, r in sorted(by_id.items()):
            bounds = tuple(int(v) for v in r["bounds"])
            if wid in held and (not r.get("framed") or not _outside(bounds, primary)):
                return None
            entries.append((wid, int(r["pid"]), bounds, wid in held))
        return primary, tuple(entries)

    def target_frame(self):
        # The local pre-click comparison consumes pixels, never the wire payload.
        return self.private_frame(encode=False)

    def private_frame(self, *, encode=True):
        self._frame_native = self.native_last = None
        fast = exempt = None
        if self.sensitive_visible():
            # Share only a GDI primary-display frame, and only while every sensitive window
            # is provably off the primary display before and after the pixels are read.
            exempt = self.off_primary_snapshot()
            if exempt is None:
                return None
            fast = self.fast_pixels()
            if fast is None or fast[0].size != exempt[0]:
                return None  # the driver fallback never carries the exemption
            if self.off_primary_snapshot() != exempt:
                return None  # anything moved, appeared or changed owner while pixels were read
        data = self.grab(fast, encode=encode)
        native, self.native_last = self.native_last, None
        try:
            active: Optional[str] = str(self.current()[0])
        except ValueError:
            active = None  # protected/unknown focus: the frame is safe to share, input stays refused
        if exempt is None and self.sensitive_visible():
            return None
        if sys.platform == "win32" and active is not None:
            # Remember where the active window was in this frame; a click from it refuses if it moved.
            # Stored on the frame object itself: a dict keyed by id() hands a freed frame's
            # geometry to the next frame CPython allocates at the same address.
            from .windwalker_win32 import window_geometry

            try:
                self.last.windwalker_geometry = (int(active), window_geometry(int(active))[1])
            except OSError:
                pass
        self._frame_native = native
        return data, self.last, active


    def frame_focus(self, active):
        """Focused-window box (0-1000) where the OS layer recorded one for this frame."""
        if active is None:
            return {"focus": None, "protected": True}  # protected or unknown focus
        from .windwalker_screen import norm_box

        geom = getattr(getattr(self, "last", None), "windwalker_geometry", None)
        if geom and str(geom[0]) == str(active):
            return {"focus": norm_box(*geom[1], getattr(self, "size", None)), "protected": False}
        return {"focus": None, "protected": False}

    # ----- input ----------------------------------------------------------
    def settle(self, wid, timeout=1.0, need=2):
        end, hits = time.monotonic() + timeout, 0
        while time.monotonic() < end:
            try:
                hits = hits + 1 if self.frontmost()["window_id"] == wid else 0
            except ValueError:
                hits = 0
            if hits >= need:
                return
            time.sleep(0.05)
        raise ValueError("Focus unavailable")

    def open_app(self, op, epoch):
        from .windwalker_win32 import installed_apps, launch, owns_window, resolve_app, restore_app

        app = resolve_app(op["text"], installed_apps())
        if not direct_mode() and (is_hermes({"app_name": app.name}) or PROTECTED.search(f"{app.name} {app.identity} {app.executable}")):
            raise ValueError("Protected window")
        rows = [row for row in self.visible() if owns_window(app, row)]
        self.guard(epoch)
        if rows:
            if self.blocked(rows[0]):
                raise ValueError("Protected window")
            return self.activate_window(rows[0], epoch)
        self.mark(epoch)
        restored = restore_app(app, lambda: self.mark(epoch))
        self.mark(epoch)  # a stop during the restore lookup must not launch or activate
        if not restored:
            launch(app)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.guard(epoch)
            time.sleep(0.15)
            for row in self.visible():
                if not owns_window(app, row) or self.blocked(row):
                    continue
                if (self.focused() or {}).get("window_id") == row["window_id"]:
                    return int(row["window_id"])
                # Shell activation may create the window behind the current app.
                # Focus that verified window once; never launch a second copy.
                return self.activate_window(row, epoch)
        raise ValueError("Focus unavailable")

    def focus(self, op, epoch):
        if op["action"] == "open_app":
            return self.open_app(op, epoch)
        want = op["text"].strip().casefold()
        available = [w for w in self.visible() if not self.blocked(w)]
        for row in available:
            if row.get("app_name", "").casefold().removesuffix(".exe") == want:
                return self.activate_window(row, epoch)
        rows = [w for w in available if want in str(w.get("title", "")).casefold()]
        exact = [w for w in rows if str(w.get("title", "")).strip().casefold() == want]
        matches = exact if len(exact) == 1 else rows
        if len(exact) != 1 and rows and sys.platform == "win32":
            # A window title names only its active tab, and only loosely here ("Inbox Archive - App" for
            # "Inbox"). An inactive tab named exactly that is the better identity: select it by name.
            from . import windwalker_tabs as tabs

            heads = {re.split(r"\s+[-–—|]\s+", tabs.norm(w.get("title", "")))[0] for w in rows}
            if want not in heads:
                reader = self.tab_reader() or SomTabReader(self)
                try:
                    named = [t for w in self.tab_windows(rows)[:8]
                             for t in reader.tabs(int(w["window_id"]), int(w["pid"])) if tabs.norm(t.name) == want]
                except OSError:
                    named = []  # no tab tree: the window title match still stands
                if named:
                    return self.focus_tab(available, want, epoch)
        if not matches and sys.platform == "win32":
            return self.focus_tab(available, want, epoch)
        if not matches:
            # Zero matches is not ambiguity. Never split a request into title fragments: the
            # extra text may name another tab in that window, and hidden titles stay unreported.
            raise ValueError("No window")
        if len(matches) != 1:
            raise ValueError("Ambiguous window")
        return self.activate_window(matches[0], epoch)

    @staticmethod
    def tab_title(label):
        # Some accessible names append a changing memory metric to the title.
        return re.sub(r"\s+-\s+memory usage(?:\s*-|:)\s*[\d.,]+\s*[kmgt]?b$", "", (label or "").strip().casefold())

    def tab_reader(self):
        """UI Automation tab reader on Windows (hierarchy + selection state); None elsewhere."""
        from .windwalker_tabs import uia_reader

        return uia_reader()

    def tab_window_title(self, wid):
        """The live title of window ``wid`` (re-enumerated, never a cached row); None when gone."""
        live = next((w for w in self.visible() if str(w.get("window_id")) == str(wid)), None)
        return None if live is None else str(live.get("title", ""))

    def title_names_tab(self, wid, name):
        """``windwalker_tabs.title_names`` level of the live window title for ``name`` (0 when gone)."""
        from .windwalker_tabs import WindowTitles

        return WindowTitles(self.tab_window_title)(wid, name)

    def tab_title_evidence(self):
        from .windwalker_tabs import WindowTitles

        return WindowTitles(self.tab_window_title)

    def tab_windows(self, rows):
        return [r for r in rows if r.get("can_focus", True) and r.get("title") and not self.blocked(r)
                and not self.sensitive(r)]

    def select_tab(self, title, epoch, ordinal=0, scope="auto", rows=None):
        """Parent API: select the one tab named ``title`` among visible app windows and verify it.

        Returns ``windwalker_tabs.TabResult``. Raises ValueError with a worker refusal reason:
        "No window" / "Ambiguous window" before any input, "Focus unavailable" when the tab did not
        report selected afterwards (input was sent once and is never retried), "Stopped" on Stop.
        """
        from . import windwalker_tabs as tabs

        rows = self.tab_windows(self.visible() if rows is None else rows)
        if len(rows) > 8:
            raise ValueError("Ambiguous window")
        reader = self.tab_reader() or SomTabReader(self)
        try:
            return tabs.select_tab(
                title, rows, reader, ordinal=ordinal, scope=scope, timeout=0.6,
                guard=lambda: self.guard(epoch), mark=lambda: self.mark(epoch),
                activate=lambda row: self.activate_tab_window(row, epoch),
                title_says=self.tab_title_evidence(), ready=self.tab_focus_ready,
            )
        except tabs.TabError as exc:
            raise ValueError(str(exc)) from exc
        except OSError as exc:
            raise ValueError("Focus unavailable") from exc

    def tab_focus_ready(self, tab):
        if self.current() != (tab.hwnd, tab.pid):
            raise ValueError("Target changed")

    def activate_tab_window(self, row, epoch):
        wid = self.activate_window(row, epoch)
        if self.current() != (wid, row["pid"]):
            raise ValueError("Target changed")
        return wid

    def focus_tab(self, rows, want, epoch):
        # Inactive tabs have no top-level window title: resolve the spoken title against the tabs of
        # visible app windows (chrome tabs before page tabs), select exactly one, verify its state.
        from .windwalker_tabs import SelectedTabWindow
        result = self.select_tab(want, epoch, rows=rows)
        return SelectedTabWindow(result.hwnd) if result.verified else result.hwnd

    def tab_target(self, op):
        """``(title, ordinal)`` when a click names a tab to switch to (Windows), else None."""
        if sys.platform != "win32" or op.get("action") not in ("click", "double_click"):
            return None
        from .windwalker_tabs import tab_request

        model = tab_request(str(op.get("target", "")))
        spoken = str(getattr(self, "turn_text", "")).strip().casefold()
        if not spoken or op["action"] != "click":
            return model
        # Live can omit "tab" in transcription or label a point with the adjacent
        # plural title. Prefer an explicit spoken switch only on a real tab strip.
        # Only the initial navigation can borrow a title from a compound
        # instruction. A later click must never be redirected to its first tab.
        if any(step.get("action") not in ("label", "clear") for step in getattr(self, "sent", ())):
            return model
        spoken = re.split(r"(?<=\btab)(?:[.!?]\s+|[,;]\s*|\s+(?:and|then)\s+)|"
                          r"[.!?,;]\s+(?=(?:(?:and|then)\s+)*(?:set|fill|type|enter|click|select|change|put|update|save)\b)",
                          spoken, maxsplit=1)[0]
        # A request to read the destination isn't part of its name. Don't split
        # arbitrary conjunctions: they may be part of a title or a second action.
        spoken = re.split(r"(?:[.!?]\s+|,?\s+and\s+)(?:tell me|read me|what['’]s|what is|what do you see)\b",
                          spoken, maxsplit=1)[0]
        match = re.fullmatch(r"(?:(?:actually|no|please|okay|now)[., ]+)*(?:switch|go|jump) to "
                             r"(?:the )?(.+?)(?: tab)?(?: instead)?[.!?]*", spoken)
        if not match:
            return model
        title = match[1]
        if model and model[0] == title:
            return model
        from .windwalker_tabs import candidates, grouped_request, norm

        grouped = grouped_request(title)
        if grouped and model:
            return grouped
        wid, pid = self.current()
        reader = self.tab_reader() or SomTabReader(self)
        try:
            strip = reader.tabs(wid, pid, documents=False)
        except (OSError, RuntimeError, TimeoutError):
            return model
        x, y = self.native_point(op)
        if any(t.rect[0] <= x < t.rect[2] and t.rect[1] <= y < t.rect[3] for t in strip):
            if grouped:
                return grouped
            hits = candidates(strip, title)
            if hits and norm(hits[0].name) == title:
                return title, 0
            # Live often drops the spoken ordinal from the click label. Prefer a
            # literal title (e.g. First Aid) above, then resolve among exact twins.
            named = tab_request(title + " tab")
            if named and named[1] and any(norm(t.name) == named[0] for t in strip):
                return named
            if len(hits) == 1 and len(title.split()) >= 2 and re.search(r"\b(?:tab|instead)\b", spoken):
                return norm(hits[0].name), 0
        return model

    def visual_tab_click(self, op, epoch, wid, pid, geometry, request):
        """A click that names a tab selects that tab by name across the whole strip, not by the
        model's point. Chrome tabs win over page tabs; duplicates refuse; selection is verified."""
        from . import windwalker_tabs as tabs

        title, ordinal = request
        som = SomTabReader(self, element_click=geometry is None)
        reader = self.tab_reader() or som
        try:
            found = reader.tabs(wid, pid, documents=False)
            if not tabs.candidates(found, title):
                found += reader.tabs(wid, pid, documents=True)
        except OSError:
            # UI Automation unavailable for this window (COM failure, elevated target): use the snapshot.
            self.rt().log("tab_reader_failed")
            reader = som
            found = reader.tabs(wid, pid, documents=False)
        try:
            target = tabs.resolve(found, title, ordinal)
        except tabs.TabError as exc:
            self.rt().log("tab_resolve", code=exc.code, matches=exc.matches, tabs=len(found))
            raise ValueError("Ambiguous tab" if exc.code == "ambiguous_tab" else "Tab not found") from exc
        row = next((w for w in self.visible() if w.get("window_id") == wid and w.get("pid") == pid), None)
        if row is None or self.blocked(row):
            raise ValueError("Focus changed")

        def click(x, y):
            self.point_guard(wid, pid, x, y, geometry)
            self.guard(epoch)
            if self.current() != (wid, pid):
                raise ValueError("Focus changed")
            self.point_guard(wid, pid, x, y, geometry)
            self.mark(epoch)
            self.physical_click(x, y, 1)

        def same_window(_row):
            if self.current() != (wid, pid):
                raise ValueError("Focus changed")
            return wid

        try:
            result = tabs.select_tab(
                target.name, [row], reader, pinned=target, basis=found, timeout=0.8,
                guard=lambda: self.guard(epoch), mark=lambda: self.mark(epoch), activate=same_window,
                click=click if geometry is not None else None, title_says=self.tab_title_evidence(), ready=self.tab_focus_ready,
            )
        except tabs.TabError as exc:
            self.rt().log("tab_select", code=exc.code)
            if exc.code in ("not_selected", "no_select_route"):
                raise ValueError("Tab not confirmed") from exc
            raise ValueError(str(exc)) from exc
        self.rt().log("tab_select", method=result.method, document=result.in_document, verified=result.verified)
        if (result.verified and result.selected_by_state and target.selected is True
                and not target.in_document and reader is not som):
            return tabs.UnchangedTabWindow(wid)
        return tabs.SelectedTabWindow(wid) if result.verified else wid

    def physical_click(self, x, y, count):
        try:
            # No pid/window_id: x, y are true physical screen pixels (get_screen_size space).
            r = self.b.call_tool(
                "click",
                {"x": int(x), "y": int(y), "scope": "desktop", "button": "left", "count": count},
                timeout=10.0,
            )
        except (RuntimeError, OSError, ValueError, TimeoutError) as exc:
            raise ValueError("Input unavailable") from exc
        if not isinstance(r, dict) or r.get("isError"):
            raise ValueError("Input unavailable")  # never replay a click through another route

    def activate_window(self, row, epoch):
        wid, pid = int(row["window_id"]), int(row["pid"])
        self.guard(epoch)
        self.mark(epoch)
        r = self.b.bring_to_front(pid=pid, window_id=wid)
        if not getattr(r, "ok", False):
            raise ValueError("Focus unavailable")
        self.settle(wid)
        if self.current()[0] != wid:
            raise ValueError("Focus unavailable")
        return wid

    def native_point(self, op) -> tuple[int, int]:
        if not self.native_size:
            raise ValueError("No current frame")
        from .windwalker_screen import number

        w, h = self.native_size
        return min(w - 1, number(op["x"]) * w // 1000), min(
            h - 1, number(op["y"]) * h // 1000
        )

    @staticmethod
    def hit(elements, x: int, y: int):
        """The single element under (x, y): innermost of a strictly nested chain; otherwise refuse."""

        def inside(e):
            ex, ey, ew, eh = e.bounds
            return ew > 0 and eh > 0 and ex <= x < ex + ew and ey <= y < ey + eh

        def contains(outer, inner):
            ox, oy, ow, oh = outer.bounds
            ix, iy, iw, ih = inner.bounds
            return ox <= ix and oy <= iy and ix + iw <= ox + ow and iy + ih <= oy + oh

        hits = sorted(
            (e for e in elements if inside(e)), key=lambda e: e.bounds[2] * e.bounds[3]
        )
        if not hits:
            raise ValueError("No target")
        if len(hits) > 1 and hits[0].bounds == hits[1].bounds:
            raise ValueError("Ambiguous target")
        if not all(contains(outer, hits[0]) for outer in hits[1:]):
            raise ValueError("Ambiguous target")
        return hits[0]

    def nearby_spoken_labels(self, elements, x, y, heard):
        # A text label may be the only landmark in a custom row.
        if not self.native_size:
            return []
        w, h = self.native_size
        matches = []
        for e in elements:
            label = (e.label or "").strip().casefold()
            if e.role.casefold() not in {"text", "hyperlink", "listitem"} or not 4 <= len(label) <= 90:
                continue
            left, top, width, height = e.bounds
            if not (0 < width < w / 2 and 0 < height < h / 8 and 0 <= left < w and 0 <= top < h):
                continue
            if not (top - h * .04 <= y <= top + height + h * .04 and left - w * .11 <= x <= left + width + w * .11):
                continue
            if re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", heard):
                matches.append(e)
        return matches

    def spoken_form_button(self, op, elements, buttons, x, y, heard):
        # Live can omit target entirely and aim at the status below a button.
        # Only correct the click immediately following entry, before risk checks.
        sent = getattr(self, "sent", ())
        if (not sent or sent[-1].get("action") != "type" or op.get("action") != "click"
                or isinstance(op, EntryClick) or not self.native_size):
            return []
        match = re.search(r"(?:^|[.!?;]\s+|\bthen )(?:please )?click (?:on )?(?:the )?"
                          r"([^.!?;]+?)(?: button)?(?=[.!?;]|$| and (?:tell|read|report)\b)", heard)
        if not match or re.search(r"\b(?:cancel|stop|wait|instead|never mind|don't|don’t|do not)\b", heard):
            return []
        named = [b for b in buttons if b.role.casefold() == "button" and b.label.strip().casefold() == match[1]]
        if len(named) != 1:
            return []
        left, top, width, height = named[0].bounds
        if not (left <= x < left + width and 0 < height and
                max(top - y, y - top - height) <= min(height, self.native_size[1] * .04)):
            return []
        for e in elements:
            a, b, w, h = e.bounds
            if e is not named[0] and a <= x < a + w and b <= y < b + h and e.role.casefold() not in (
                    "text", "document", "pane", "window", "group"):
                return []
        return named

    def align_named_button(self, op, elements, x, y):
        target = str(op.get("target", "")).casefold()
        heard = getattr(self, "_heard", "").casefold()
        roles = {"button", "listitem", "treeitem", "checkbox", "radiobutton", "hyperlink", "menuitem"}
        buttons = [e for e in elements if e.role.casefold() in roles and e.label and len(e.label.strip()) >= 3]
        named = []
        for button in buttons:
            label = button.label.strip().casefold()
            pattern = r"(?<!\w)" + re.escape(label) + r"(?!\w)"
            if re.search(pattern, target) and re.search(pattern, heard):
                named.append(button)
        if not named and not target and re.search(r"\b(?:open|select|choose|click|pick)\b", heard):
            named = self.spoken_form_button(op, elements, buttons, x, y, heard)
            if not named:
                named = self.nearby_spoken_labels(elements, x, y, heard)
        if not named and re.search(r"\bsearch\b", target) and re.search(r"\b(box|field|input|bar)\b", target):
            named = [e for e in elements if e.role.casefold() in {"edit", "combobox", "searchbox"}
                     and re.search(r"\bsearch\b", e.label or "", re.IGNORECASE)]
        if len(named) != 1:
            return x, y
        left, top, width, height = named[0].bounds
        if not self.native_size:
            raise ValueError("No current frame")
        w, h = self.native_size
        if width <= 0 or height <= 0 or max(left - x, x - left - width, top - y, y - top - height) > max(w, h) * 0.16:
            raise ValueError("Target changed")
        op["x"] = round((left + width // 2) * 1000 / w)
        op["y"] = round((top + height // 2) * 1000 / h)
        point = self.native_point(op)
        # Descendant text and decorative icons commonly overlap the control.
        # Re-evaluate risk at the aligned point rather than requiring a leaf.
        return point

    def align_tab(self, op, elements, x, y):
        # Resolve a named control against the current tree before risk checks.
        # Never substitute a differently named button after a page change.
        if sys.platform == "win32" and self.native_size:
            request = self.tab_target(op)
            if request:
                return self.align_named_tab(op, elements, x, y, request)
            x, y = self.align_named_button(op, elements, x, y)
        # Windows UIA tab rectangles overlap neighbouring tabs and their Close buttons.
        target = str(op.get("target", "")).casefold()
        if not re.search(r"\btab\b", target) or re.search(r"\b(?:close|remove|new|add|mute)\b", target):
            return x, y
        nearby = []
        for item in elements:
            if item.role.casefold() != "tabitem":
                continue
            left, top, width, height = item.bounds
            if width > 0 and height > 0 and left - 12 <= x < left + width + 12 and top - 12 <= y < top + height + 12:
                nearby.append(item)
        if not nearby:
            return x, y
        named = []
        for item in nearby:
            title = self.tab_title(item.label)
            if len(title) >= 2 and title in target:
                named.append(item)
        if len(named) == 1:
            left, top, width, height = named[0].bounds
            x, y = left + width // 2, top + height // 2
            if not self.native_size:
                raise ValueError("No current frame")
            w, h = self.native_size
            op["x"], op["y"] = round(x * 1000 / w), round(y * 1000 / h)
            x, y = self.native_point(op)
        if self.hit(elements, x, y).role.casefold() != "tabitem":
            raise ValueError("Ambiguous target")
        return x, y

    def align_named_tab(self, op, elements, x, y, request):
        """Point a named-tab click at that tab anywhere in the strip (the model's x is often a tab or
        two off on a thin strip), clear of its Close button. Unresolved names keep the point; the
        click itself then refuses with the precise reason before any input."""
        from . import windwalker_tabs as tabs

        try:
            target = tabs.resolve(tabs.som_tabs(elements, 0, 0), *request)
        except tabs.TabError:
            return x, y
        point = tabs.safe_point(target)
        if point is None:
            return x, y
        w, h = self.native_size
        op["x"], op["y"] = round(point[0] * 1000 / w), round(point[1] * 1000 / h)
        return self.native_point(op)

    # ----- Windows visual-first point clicks ---------------------------------
    def physical_click_ready(self) -> bool:
        """cua-driver's ``click`` takes ``scope:"desktop"`` screen-absolute physical pixels on Windows."""
        session = getattr(self.b, "_session", None)
        try:
            return bool(session and session.supports_input_property("click", "scope"))
        except Exception:  # health: allow BLE001 -- capability probe only; absent means use the element route
            return False

    def focus_point(self, op, epoch):
        """Route a visible Windows click by its actual owner, not the HUD's keyboard focus."""
        from .windwalker_win32 import point_owner, window_geometry

        point = self.native_point(op)
        hit = point_owner(*point)
        wid, pid = hit["window_id"], hit["pid"]
        if hit["foreground"] in (wid, hit["root_owner"]) and hit["foreground"]:
            return
        if not direct_mode() and str((self.focused() or {}).get("pid")) != self.owner():
            return
        row = next((r for r in self.visible() if r.get("window_id") == wid and r.get("pid") == pid), None)
        if not row or self.blocked(row):
            raise ValueError("No target" if not row else "Protected window")
        old = window_geometry(wid)
        if old[0] != pid or point_owner(*point) != hit:
            raise ValueError("Target changed")
        self.activate_window(row, epoch)
        self.guard(epoch)
        if window_geometry(wid) != old or point_owner(*point)["window_id"] != wid:
            raise ValueError("Target changed")
        self.expected = str(wid)
        self.expected_parent = None

    def point_guard(self, wid: int, pid: int, x: int, y: int, geometry=None) -> None:
        """Refuse unless a physical click at (x, y) lands in the focused, expected top-level window.

        Mirrors the driver's WindowFromPoint + GA_ROOT resolution, so covered points, the HUD, another
        app, a moved/resized window, or a focus change all refuse before input. No pixel comparison.
        """
        from .windwalker_win32 import point_owner, window_geometry

        try:
            hit = point_owner(x, y)
            gpid, rect = window_geometry(wid)
        except OSError as exc:
            raise ValueError("Window geometry unavailable") from exc
        if hit["foreground"] != wid or gpid != pid:
            raise ValueError("Focus changed")
        left, top, width, height = rect
        if not (left <= x < left + width and top <= y < top + height):
            raise ValueError("Outside focused window")
        if geometry is not None and geometry != (wid, rect):
            raise ValueError("Target changed")  # the window moved or resized since the model's frame
        if hit["window_id"] == wid:
            return
        # Same-app owned popups (menus, dropdowns) sit above their owner and may take the click.
        # They are often untitled, so judge their identity, not blocked()'s empty-title rule.
        if hit["pid"] == pid and hit["root_owner"] == wid:
            row = next((w for w in self.visible() if int(w.get("window_id", 0)) == hit["window_id"]),
                       {"window_id": hit["window_id"], "pid": hit["pid"]})
            if not (is_protected(row, int(self.owner())) or SENSITIVE.search(_text(row))):
                return
        raise ValueError("Target covered")

    def frame_geometry(self):
        """(wid, rect) the newest seen frame was captured with, or None when not recorded."""
        shots = self.seen()
        if not shots:
            return None
        return getattr(shots[-1][1], "windwalker_geometry", None)

    def label_scale(self) -> float:
        """Frame pixels per label DIP. Windows: get_screen_size is physical while Electron sizes
        labels in DIPs of the primary display, so the primary display's DPI scale applies too."""
        scale = super().label_scale()
        if sys.platform == "win32":
            from . import windwalker_win32

            try:
                scale *= windwalker_win32.primary_scale()
            except (OSError, AttributeError, ValueError):
                pass  # unknown scale: keep the 100% mask rather than refusing every click
        return scale

    def label_hidden(self, op) -> bool:
        """True when the target point sat mostly under a HUD label in a seen frame (the model could not see it)."""
        from .windwalker_screen import label_rect

        if not getattr(self, "size", None) or not self.native_size:
            return False
        x, y = self.point(op, self.size)
        scale = self.label_scale()
        for _, _, labels in self.seen():
            for _, lx, ly in labels:
                left, top, right, bottom = label_rect(lx, ly, self.size, scale)
                if left <= x <= right and top <= y <= bottom:
                    return True
        return False

    @staticmethod
    def check_tab_button(op, element, elements, wid, pid):
        if element is not None and str(element.role).casefold() in ("button", "axbutton"):
            # A tab's own child action (Close, Mute) is never a switch: the target must name that
            # action, and a target that also names a tab must name the tab that owns the button.
            from . import windwalker_tabs as tabs

            bx, by, bw, bh = element.bounds
            owner = next((t for t in tabs.som_tabs(elements, wid, pid) if (bx, by, bx + bw, by + bh) in t.blockers), None)
            if owner is not None:
                said = tabs.norm(op.get("target", ""))
                verb = next(iter(re.findall(r"[^\W\d_]+", tabs.norm(element.label))), "")
                spoken = re.compile(r"(?<!\w)" + re.escape(verb) + r"(?!\w)")
                if not verb or not spoken.search(said):
                    raise ValueError("Ambiguous target")
                named = tabs.tab_request(spoken.sub(" ", said))
                if named:
                    try:
                        if tabs.resolve(tabs.som_tabs(elements, wid, pid), *named).key != owner.key:
                            raise ValueError("Ambiguous target")
                    except tabs.TabError as exc:
                        raise ValueError("Ambiguous target") from exc

    def entry_point(self, op, elements, x, y):
        # A field followed by typing is navigation, unlike a toggle at the same
        # coordinates. Never infer this from the model's free-form target label.
        if not isinstance(op, EntryClick) or not self.native_size:
            return x, y
        candidates = []
        for e in elements:
            left, top, width, height = e.bounds
            if width <= 0 or height <= 0 or not left <= x < left + width:
                continue
            field = e.role.casefold() in {"edit", "searchbox", "textbox"}
            if top <= y < top + height:
                if field:
                    op.edit_hit = True
                return x, y
            if field and min(abs(y - top), abs(y - top - height)) <= self.native_size[1] * 0.16:
                candidates.append((left + width // 2, top + height // 2))
        if len(candidates) != 1:
            return x, y
        point = candidates[0]
        try:
            hit = self.hit(elements, *point)
        except ValueError:
            return x, y
        if hit is None or hit.role.casefold() not in {"edit", "searchbox", "textbox"}:
            return x, y
        op.edit_hit = True
        return point

    def visual_click(self, op, epoch, name):
        """Physical point click from the frame the model saw. AX is optional: canvases, games, empty
        or lazy UIA trees all work. Protection comes from focus/geometry, not from an element match."""
        self.fresh()
        request = self.tab_target(op)
        if not request and self.label_hidden(op):
            raise ValueError("Target changed")  # a named tab is resolved by name, not by the hidden point
        seen_geometry = getattr(self, "_requested_geometry", None) or self.frame_geometry()
        self.recent_grab()
        wid, pid = self.current()
        self.accept_active(wid)
        if request:
            # UIA resolves and verifies the tab. Only capture a SOM snapshot on fallback.
            return self.visual_tab_click(op, epoch, wid, pid, seen_geometry, request)
        x, y = self.native_point(op)
        # AX and SOM both call get_window_state. Consume only this click's risk
        # snapshot, after refresh_target checked the pixels, never across inputs.
        checked = self.__dict__.pop("_checked_click", None)
        recent = self.recent_ax(pid, wid, max_age=0.35, after=getattr(self, "acted_at", 0.0)) if checked is op else None
        try:
            if recent and recent.elements:
                elements = recent.elements
            else:
                elements = self.b.capture(mode="som", pid=pid, window_id=wid).elements or []
        except (RuntimeError, OSError, ValueError, TimeoutError, AttributeError):
            elements = []  # canvas / custom-drawn / hung provider: the point route still works
        x, y = self.entry_point(op, elements, x, y)
        try:
            element = self.hit(elements, x, y) if elements else None
        except ValueError:
            element = None  # overlapping or no element under the point: not a reason to refuse
        if element is not None and (
            (element.window_id and element.window_id != wid)
            or (element.pid and element.pid != pid)
            or terminal_control(element)
        ):
            raise ValueError("Protected control")
        self.check_tab_button(op, element, elements, wid, pid)
        self.rt().log("visual_point", x=x, y=y, wid=wid, pid=pid, geometry=seen_geometry, elements=len(elements))
        self.point_guard(wid, pid, x, y, seen_geometry)
        self.guard(epoch)
        if self.current() != (wid, pid):
            raise ValueError("Focus changed")
        self.point_guard(wid, pid, x, y, seen_geometry)  # last check, immediately before input
        self.mark(epoch)
        self.physical_click(x, y, 2 if name == "double_click" else 1)
        time.sleep(0.08)
        return self.current()[0]  # a click that raised a protected surface stops the batch

    def control_context(self, op):
        self._ax_last = self._checked_click = None
        target = super().control_context(op)
        if sys.platform == "win32" and op.get("action") in ("click", "double_click") and target[0]:
            # The risk check must describe the window the point actually hits, AX or not.
            wid, pid = target[0]
            self.point_guard(wid, pid, *self.native_point(op))
            self._checked_click = op
        return target

    def click(self, op, epoch, name):
        """Windows: physical point click behind focus/geometry guards. Elsewhere (or on drivers without
        desktop-scope clicks): clicks land only on one accessibility element of the focused window."""
        if sys.platform == "win32" and self.physical_click_ready():
            return self.visual_click(op, epoch, name)
        self.fresh()
        self.grab()
        if self.changed(op):
            raise ValueError("Target changed")
        wid, pid = self.current()
        self.accept_active(wid)
        request = self.tab_target(op)
        if request:
            return self.visual_tab_click(op, epoch, wid, pid, None, request)
        cap = self.b.capture(mode="som", pid=pid, window_id=wid)
        point = self.native_point(op)
        element = self.hit(cap.elements, *point)
        if sys.platform == "win32" and element.role.casefold() in {"document", "pane", "window"}:
            # Chromium often exposes only the Document on the first accessibility walk.
            # Re-read the tree once before dispatch, never resend a click.
            time.sleep(0.12)
            self.guard(epoch)
            cap = self.b.capture(mode="som", pid=pid, window_id=wid)
            element = self.hit(cap.elements, *point)
            if element.role.casefold() in {"document", "pane", "window"}:
                raise ValueError("No target")
        if (
            (element.window_id and element.window_id != wid)
            or (element.pid and element.pid != pid)
            or terminal_control(element)
        ):
            raise ValueError("Protected control")
        if sys.platform == "win32":
            self.check_tab_button(op, element, cap.elements, wid, pid)
        target = {"element": element.index}
        if sys.platform == "darwin" and element.role in (
            "AXTextField",
            "AXTextArea",
            "AXComboBox",
        ):
            # Text inputs don't implement AXPress. Choose one route, never replay.
            left, top, width, height = _mac_window_origin(wid)
            x, y = self.native_point(op)
            if not (left <= x < left + width and top <= y < top + height):
                raise ValueError("Outside focused window")
            target = {"x": round(x - left), "y": round(y - top)}
        self.guard(epoch)
        if self.current() != (wid, pid):
            raise ValueError("Focus changed")
        self.mark(epoch)
        r = self.b.click(
            **target,
            click_count=2 if name == "double_click" else 1,
            delivery_mode="foreground",
        )
        if not getattr(r, "ok", False):
            raise ValueError("Input unavailable")
        time.sleep(0.08)
        return self.current()[
            0
        ]  # a click that raised a protected surface stops the batch

    def act(self, op, epoch):
        """DesktopScreen.act with platform key translation; focus/click use the native overrides."""
        if isinstance(op, dict) and op.get("action") == "key":
            self.validate(op)
            from .windwalker_superkey import needs_native

            if not needs_native(op["key"]):  # Win/Super stays canonical for the native helper
                op = {**op, "key": translate_key(op["key"])}
            self._translated = True
        try:
            return super().act(op, epoch)
        finally:
            self._translated = False

    def validate(self, op):
        if getattr(self, "_translated", False) and op.get("action") == "key":
            return  # already validated against the portable key grammar before translation
        super().validate(op)


class SomTabReader:
    """Tab source from the driver's flat SOM snapshot (names + bounds, no hierarchy, rarely state).

    ``select`` clicks the tab's own accessibility element when ``element_click`` (no pixel, so no
    Close button); otherwise it returns False and the caller clicks a ``safe_point``.
    """

    def __init__(self, screen, cached=None, element_click=True):
        self.screen, self.cached, self.element_click = screen, dict(cached or {}), element_click

    def tabs(self, hwnd, pid, documents=False):
        from .windwalker_tabs import som_tabs

        if documents:
            return []  # a flat snapshot cannot tell page tabs apart; everything counts as the strip
        elements = self.cached.pop((hwnd, pid), None)
        if elements is None:
            elements = self.screen.b.capture(mode="som", pid=pid, window_id=hwnd).elements or []
        return som_tabs(elements, hwnd, pid)

    def select(self, tab):
        if not self.element_click:
            return False
        r = self.screen.b.click(element=tab.index, click_count=1, delivery_mode="foreground")
        if not getattr(r, "ok", False):
            raise ValueError("Input unavailable")
        return True


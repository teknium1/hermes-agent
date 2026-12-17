"""Win/Super chords, which the TryCUA backend cannot express.

Windows: one SendInput batch of virtual-key events (press in order, release in
reverse). X11: ``xdotool key --clearmodifiers super+...``. Wayland and any other
session are refused. Only canonical chords from windwalker.canonical_key are
accepted, so the keysyms/VKs come from fixed tables, never from model text.
Callers keep their focus/epoch/approval guards; this only delivers.
"""

import os
import subprocess as sp
import sys
from typing import Callable, Optional

_MOD_VK = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "meta": 0x5B}  # VK_LWIN
_NAMED_VK = {
    "escape": 0x1B, "return": 0x0D, "tab": 0x09, "space": 0x20, "backspace": 0x08,
    "delete": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21,
    "pagedown": 0x22, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "capslock": 0x14, "numlock": 0x90, "scrolllock": 0x91, "printscreen": 0x2C,
    "pause": 0x13, "menu": 0x5D, "plus": 0xBB, "equal": 0xBB, "minus": 0xBD,
    "comma": 0xBC, "period": 0xBE, "slash": 0xBF, "backslash": 0xDC,
    "semicolon": 0xBA, "quote": 0xDE, "backquote": 0xC0, "bracketleft": 0xDB,
    "bracketright": 0xDD, "volumeup": 0xAF, "volumedown": 0xAE, "volumemute": 0xAD,
    "playpause": 0xB3, "nexttrack": 0xB0, "prevtrack": 0xB1,
}
_MOD_X11 = {"ctrl": "ctrl", "alt": "alt", "shift": "shift", "meta": "super"}
_NAMED_X11 = {
    "escape": "Escape", "return": "Return", "tab": "Tab", "space": "space",
    "backspace": "BackSpace", "delete": "Delete", "insert": "Insert", "home": "Home",
    "end": "End", "pageup": "Prior", "pagedown": "Next", "left": "Left", "up": "Up",
    "right": "Right", "down": "Down", "capslock": "Caps_Lock", "numlock": "Num_Lock",
    "scrolllock": "Scroll_Lock", "printscreen": "Print", "pause": "Pause", "menu": "Menu",
    "plus": "plus", "equal": "equal", "minus": "minus", "comma": "comma", "period": "period",
    "slash": "slash", "backslash": "backslash", "semicolon": "semicolon",
    "quote": "apostrophe", "backquote": "grave", "bracketleft": "bracketleft",
    "bracketright": "bracketright", "volumeup": "XF86AudioRaiseVolume",
    "volumedown": "XF86AudioLowerVolume", "volumemute": "XF86AudioMute",
    "playpause": "XF86AudioPlay", "nexttrack": "XF86AudioNext", "prevtrack": "XF86AudioPrev",
}


def needs_native(key, platform: Optional[str] = None) -> bool:
    """Route before delivery; never retry a shortcut after an ambiguous result."""
    platform = platform or sys.platform
    if not isinstance(key, str) or platform == "darwin":
        return False
    *mods, main = key.split("+")
    # XAML editors handle navigation in the focused document. Their menus
    # need not advertise a UIA accelerator for these foreground chords.
    if platform == "win32" and mods and set(mods) <= {"ctrl", "shift"}:
        if "ctrl" in mods and main in {"a", "c", "v", "x", "z", "y", "s", "f", "h"}:
            return True
        return main in {"home", "end", "pageup", "pagedown", "left", "right", "up", "down"}
    return "meta" in mods or main == "meta"


def x11_session(env=None) -> bool:
    env = os.environ if env is None else env
    if env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return False
    return bool(env.get("DISPLAY"))


def supported(platform: Optional[str] = None, env=None) -> bool:
    platform = platform or sys.platform
    if platform == "win32":
        return True
    return platform.startswith("linux") and x11_session(env)


def _parts(key):
    from .windwalker import MODIFIERS, canonical_key

    if not isinstance(key, str) or canonical_key(key) != key or key in MODIFIERS and key != "meta":
        raise ValueError("Invalid key")
    *mods, main = key.split("+")
    return mods, main


def win_vks(key):
    mods, main = _parts(key)
    if main == "meta":
        return [_MOD_VK["meta"]]
    if len(main) == 1 and main.isalnum():
        vk = ord(main.upper())
    elif main[0] == "f" and main[1:].isdigit():
        vk = 0x6F + int(main[1:])  # VK_F1 = 0x70 .. VK_F24 = 0x87
    else:
        vk = _NAMED_VK[main]
    return [_MOD_VK[m] for m in mods] + [vk]


def x11_combo(key):
    mods, main = _parts(key)
    if main == "meta":
        return "super"
    name = main if len(main) == 1 or (main[0] == "f" and main[1:].isdigit()) else _NAMED_X11[main]
    if name[0] == "f" and name[1:].isdigit():
        name = name.upper()
    return "+".join([_MOD_X11[m] for m in mods] + [name])


_EXTENDED_VK = {0x5B, 0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x5D}


def win_events(vks, release_only=False):
    """(vk, dwFlags) pairs: press in order, release in reverse; extended keys flagged."""
    keyup, extended = 0x0002, 0x0001
    downs = [] if release_only else [(vk, 0) for vk in vks]
    return [(vk, flag | (extended if vk in _EXTENDED_VK else 0))
            for vk, flag in downs + [(vk, keyup) for vk in reversed(vks)]]


def deliver_win(vks, inject):
    """One SendInput batch. A short count may leave Ctrl/Shift/Win held for the user's
    next real keystrokes, so release (never re-press) every key before failing."""
    events = win_events(vks)
    sent = inject(events)
    if sent != len(events):  # never release keys we didn't press, especially on a zero count
        held = min(sent, len(events) - sent)
        if held > 0:
            inject(win_events(vks[:held], release_only=True))
        raise ValueError("Input unavailable")


def _send_input_win(vks):  # pragma: no cover - needs Windows
    deliver_win(vks, _inject_win)


def _inject_win(events):  # pragma: no cover - needs Windows
    import ctypes
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    arr = (INPUT * len(events))()
    for i, (vk, flag) in enumerate(events):
        arr[i].type = 1  # INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(vk, 0, flag, 0, 0)
    return ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def send(key, platform: Optional[str] = None, env=None,
         run: Optional[Callable] = None, send_input: Optional[Callable] = None):
    """Deliver one canonical Win/Super chord on the current desktop; raise if unsupported."""
    platform = platform or sys.platform
    if not needs_native(key, platform) or not supported(platform, env):
        raise ValueError("Key not allowed")
    if platform == "win32":
        (send_input or _send_input_win)(win_vks(key))
        return "sendinput"
    combo = x11_combo(key)
    (run or (lambda argv: sp.run(argv, check=True, timeout=3, capture_output=True)))(
        ["xdotool", "key", "--clearmodifiers", combo]
    )
    return "xdotool"

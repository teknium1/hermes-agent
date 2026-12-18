"""Fresh Win32 top-level window metadata for Windwalker. No UIA tree walks.

A hung accessibility provider can cost two seconds per list_windows invocation.
We need repeated independent snapshots around each frame and input, not a cache.
UIA remains responsible for control selection and input via the desktop driver.
"""

import ctypes as c
from ctypes import wintypes as wt
import ntpath
import sys
from typing import NamedTuple


class _ThreadInfo(c.Structure):
    _fields_ = [("size", wt.DWORD), ("flags", wt.DWORD), ("active", wt.HWND),
                ("focus", wt.HWND), ("rest", wt.HWND * 4), ("caret", wt.RECT)]


def editable_class(name, style):
    return name.casefold() in {"edit", "richeditd2dpt", "richedit50w", "richedit20w"} and not (
        style & (0x20 | 0x800 | 0x08000000)  # password, read-only, disabled
    )


def _writable(user, target, name, wid, pid):
    """Raise unless target is a visible, writable, non-password editor inside wid's process."""
    owner = wt.DWORD()
    user.GetWindowThreadProcessId(target, c.byref(owner))
    if (not editable_class(name, user.GetWindowLongW(target, -16)) or owner.value != pid
            or not user.IsChild(wt.HWND(wid), target) or not user.IsWindowVisible(target)):
        raise ValueError("Protected window")
    # A password char set by EM_SETPASSWORDCHAR (RichEdit) need not appear in the style bits.
    mask = c.c_size_t()
    if not user.SendMessageTimeoutW(target, 0xD2, 0, 0, 2, 500, c.byref(mask)):  # EM_GETPASSWORDCHAR
        raise ValueError("Input unavailable")  # nothing sent yet
    if mask.value:
        raise ValueError("Protected window")


def replace_selection(wid, pid, text, guard, user=None, last_error=None):
    """Insert literal text into a focused native editor. Never retry a sent message.

    False means nothing was sent and the target is not a plain edit control, so the
    caller may use its ordinary typing route. Every other outcome raises or returns True.
    """
    from .windwalker_screen import safe_text

    text = safe_text(text)  # NUL would truncate the wide string; control chars are never typed
    if user is None:  # pragma: no cover - needs Windows
        user, last_error = c.WinDLL("user32", use_last_error=True), c.get_last_error
    last_error = last_error or (lambda: 0)
    info = _ThreadInfo()
    info.size = c.sizeof(info)
    if not user.GetGUIThreadInfo(0, c.byref(info)) or info.active != wid:
        raise ValueError("Focus changed")
    target = wt.HWND(info.focus)
    name = c.create_unicode_buffer(128)
    if not target.value or not user.GetClassNameW(target, name, len(name)):
        return False
    if not editable_class(name.value, 0):
        return False
    _writable(user, target, name.value, wid, pid)
    guard()
    if not user.GetGUIThreadInfo(0, c.byref(info)) or info.active != wid or info.focus != target.value:
        raise ValueError("Focus changed")
    limit = c.c_size_t()
    if not user.SendMessageTimeoutW(target, 0xD5, 0, 0, 2, 500, c.byref(limit)):  # EM_GETLIMITTEXT
        raise ValueError("Input unavailable")
    if limit.value and len(text.encode("utf-16-le")) > 2 * limit.value:
        raise ValueError("Invalid text")
    _writable(user, target, name.value, wid, pid)  # mask or style can change during the limit query
    if not user.GetGUIThreadInfo(0, c.byref(info)) or info.active != wid or info.focus != target.value:
        raise ValueError("Focus changed")
    guard()  # password and length probes may have blocked while stop was pressed
    # EM_REPLACESEL with undo enabled. Avoid VK_PACKET coalescing in busy editors.
    result = c.c_size_t()
    if not user.SendMessageTimeoutW(target, 0xC2, 1, c.c_wchar_p(text), 2, 1500, c.byref(result)):
        # ERROR_TIMEOUT: the message stays queued and may still land; never report "nothing done".
        raise ValueError("Timed out" if last_error() == 1460 else "Input unavailable")
    return True


_KEYUP, _UNICODE = 0x0002, 0x0004


def _foreground_is(user, wid, pid):
    """The exact foreground HWND is wid and belongs to pid."""
    hwnd = user.GetForegroundWindow()
    if not hwnd or int(hwnd) != int(wid):
        return False
    owner = wt.DWORD()
    user.GetWindowThreadProcessId(wt.HWND(int(hwnd)), c.byref(owner))
    return owner.value == int(pid)


def unicode_events(text):
    """(vk, scan, flags) down/up pairs, one per UTF-16 code unit (surrogates stay paired)."""
    units = text.encode("utf-16-le")
    events = []
    for i in range(0, len(units), 2):
        unit = int.from_bytes(units[i:i + 2], "little")
        events += [(0, unit, _UNICODE), (0, unit, _UNICODE | _KEYUP)]
    return events


def _inject(events):  # pragma: no cover - needs Windows
    class KEYBDINPUT(c.Structure):
        _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", c.c_size_t)]

    class _U(c.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", c.c_byte * 32)]

    class INPUT(c.Structure):
        _fields_ = [("type", wt.DWORD), ("u", _U)]

    arr = (INPUT * len(events))()
    for i, (vk, scan, flags) in enumerate(events):
        arr[i].type = 1  # INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return c.windll.user32.SendInput(len(events), arr, c.sizeof(INPUT))


def _foreground_user():  # pragma: no cover - needs Windows
    user = c.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, c.POINTER(wt.DWORD)]
    return user


def _deliver(wid, pid, events, guard, user, inject, uncertain):
    """One SendInput batch into the verified foreground window. Never resent.

    The desktop driver addresses windows through its own UIA cache and can answer "no window
    with window_id" for a live, focused HWND. Foreground input does not need that lookup: the
    OS routes it to the foreground window, which is checked here immediately before sending.
    """
    user = user or _foreground_user()
    inject = inject or _inject
    if not _foreground_is(user, wid, pid):
        raise ValueError("Focus changed")  # nothing sent
    guard()  # last stop gate, immediately before input
    sent = inject(events)
    if sent == len(events):
        return True
    if sent == 0:
        raise ValueError("Input unavailable")  # blocked before any event was queued
    raise ValueError(uncertain)  # part of the batch may have landed: never retry


def send_chord(wid, pid, vks, guard, user=None, inject=None):
    """Press a virtual-key chord (press in order, release in reverse) into the verified window."""
    from .windwalker_superkey import win_events

    events = [(vk, 0, flags) for vk, flags in win_events(vks)]

    def held_safe(batch):
        sent = (inject or _inject)(batch)
        if 0 < sent < len(batch):  # never leave Ctrl/Shift held for the user's next keystrokes
            held = min(sent, len(batch) - sent)  # pressed minus already released (reverse order)
            (inject or _inject)([(vk, 0, f) for vk, f in win_events(vks[:held], release_only=True)])
        return sent

    return _deliver(wid, pid, events, guard, user, held_safe, "Input unavailable")


def type_unicode(wid, pid, text, guard, user=None, inject=None):
    """Type literal text into the verified foreground window as Unicode key events."""
    from .windwalker_screen import safe_text

    return _deliver(wid, pid, unicode_events(safe_text(text)), guard, user, inject,
                    "Typing not confirmed")


class InstalledApp(NamedTuple):
    name: str
    identity: str
    executable: str


def installed_apps():
    # Shell objects stay in their COM apartment. Only local metadata leaves this call.
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        folder = win32com.client.Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
        return [InstalledApp(item.Name, item.Path, item.ExtendedProperty("System.Link.TargetParsingPath") or "")
                for item in folder.Items() if item.Name and item.Path]
    except (pythoncom.com_error, AttributeError) as exc:
        raise ValueError("App catalog unavailable") from exc
    finally:
        pythoncom.CoUninitialize()


def resolve_app(name, apps):
    key = name.casefold().strip()
    exact = {app for app in apps if app.name.casefold() == key}
    matches = exact or {app for app in apps if app.executable and
                        ntpath.basename(app.executable).casefold().removesuffix(".exe") == key}
    if len(matches) != 1:
        raise ValueError("Ambiguous app" if matches else "App not found")
    return matches.pop()


def _matches_process(pid, app):
    if sys.platform != "win32":
        return False
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wt.HANDLE
    handle = wt.HANDLE(kernel.OpenProcess(0x1000, False, pid))
    if not handle:
        return False
    try:
        buf = c.create_unicode_buffer(32768)
        size = wt.DWORD(len(buf))
        if kernel.GetApplicationUserModelId(handle, c.byref(size), buf) == 0 and buf.value == app.identity:
            return True
        size.value = len(buf)
        return bool(app.executable and kernel.QueryFullProcessImageNameW(handle, 0, buf, c.byref(size))
                    and ntpath.normcase(buf.value) == ntpath.normcase(app.executable))
    finally:
        kernel.CloseHandle(handle)


def owns_window(app, row):
    # Packaged apps can share a host PID: verify the actual child identity, never the title.
    import win32gui
    import win32process

    if _matches_process(row["pid"], app):
        return True
    if row["app_name"].casefold() != "applicationframehost.exe":
        # Some desktop apps delegate their UI to a bundled helper. Require
        # both the registered parent executable and a child in its install tree.
        if not app.executable or not row.get("can_focus"):
            return False
        import psutil

        try:
            child = psutil.Process(row["pid"])
            parent = child.parent()
            root = ntpath.normcase(ntpath.dirname(app.executable))
            return bool(parent and _matches_process(parent.pid, app)
                        and ntpath.commonpath([root, ntpath.normcase(child.exe())]) == root)
        except (psutil.Error, ValueError, OSError):
            return False
    # Suspended packaged apps detach their CoreWindow when minimized. The
    # system frame keeps its registered identity even without a child PID.
    import pythoncom
    from win32com.propsys import propsys, pscon

    pythoncom.CoInitialize()
    try:
        store = propsys.SHGetPropertyStoreForWindow(row["window_id"], propsys.IID_IPropertyStore)
        identity = store.GetValue(pscon.PKEY_AppUserModel_ID).GetValue()
        if identity:
            return identity == app.identity
    except pythoncom.com_error:
        pass  # Older frames can still be identified by a hosted process.
    finally:
        pythoncom.CoUninitialize()
    children = set()
    win32gui.EnumChildWindows(row["window_id"], lambda h, _: children.add(win32process.GetWindowThreadProcessId(h)[1]) or True, None)
    return any(_matches_process(pid, app) for pid in children)


def launch(app):
    # Win32 IDs may contain known-folder GUIDs and backslashes. Invoke the
    # registered Shell item itself, never a path built from model input.
    if sys.platform != "win32":
        raise ValueError("App unavailable")
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        folder = win32com.client.Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
        for item in folder.Items():
            if item.Path == app.identity and item.Name == app.name and (
                item.ExtendedProperty("System.Link.TargetParsingPath") or ""
            ) == app.executable:
                item.InvokeVerb()
                return
        raise ValueError("App unavailable")
    except (pythoncom.com_error, AttributeError) as exc:
        raise ValueError("App unavailable") from exc
    finally:
        pythoncom.CoUninitialize()


def restore_app(app, guard):
    if sys.platform != "win32":
        return False
    user = c.WinDLL("user32", use_last_error=True)
    for row in desktop_windows(minimized=True):
        if row["can_focus"] and owns_window(app, row):
            guard()
            h = wt.HWND(row["window_id"])
            pid = wt.DWORD()
            user.GetWindowThreadProcessId(h, c.byref(pid))
            if pid.value != row["pid"] or not user.IsIconic(h):
                raise ValueError("Focus changed")
            return bool(user.ShowWindowAsync(h, 9))  # SW_RESTORE
    return False


_PMV2 = -4  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
_GA_ROOT, _GA_ROOTOWNER = 2, 3
_DWMWA_EXTENDED_FRAME_BOUNDS = 9


def _physical(user, fn):
    # cua-driver clicks and get_screen_size use physical (Per-Monitor V2)
    # pixels. A DPI-unaware Python thread would read virtualized geometry.
    user.SetThreadDpiAwarenessContext.restype = c.c_void_p
    user.SetThreadDpiAwarenessContext.argtypes = [c.c_void_p]
    previous = user.SetThreadDpiAwarenessContext(c.c_void_p(_PMV2))
    if not previous:
        raise OSError("Physical pixel context unavailable")
    try:
        return fn()
    finally:
        user.SetThreadDpiAwarenessContext(c.c_void_p(previous))


def _window_pid(user, h):
    pid = wt.DWORD()
    return pid.value if user.GetWindowThreadProcessId(h, c.byref(pid)) else 0


def _frame(user, dwm, h):
    rect = wt.RECT()
    if dwm.DwmGetWindowAttribute(h, _DWMWA_EXTENDED_FRAME_BOUNDS, c.byref(rect), c.sizeof(rect)) != 0:
        if not user.GetWindowRect(h, c.byref(rect)):
            raise OSError("Window geometry unavailable")
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def _user32():
    user = c.WinDLL("user32", use_last_error=True)
    user.WindowFromPoint.argtypes = [wt.POINT]
    user.WindowFromPoint.restype = wt.HWND
    user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    user.GetAncestor.restype = wt.HWND
    user.GetForegroundWindow.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, c.POINTER(wt.DWORD)]
    return user


def window_geometry(hwnd):
    """``(pid, (left, top, width, height))`` of a top-level window in physical pixels."""
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    user, dwm = _user32(), c.WinDLL("dwmapi", use_last_error=True)
    h = wt.HWND(hwnd)
    if not user.IsWindow(h) or not user.IsWindowVisible(h) or user.IsIconic(h):
        raise OSError("Window unavailable")
    return _physical(user, lambda: (_window_pid(user, h), _frame(user, dwm, h)))


def primary_scale():
    """Physical pixels per DIP on the primary display (1.5 at 150%).

    The HUD sizes and places labels in Electron DIPs of the primary display while
    the worker's frame and clicks use physical pixels."""
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    user, shcore = _user32(), c.WinDLL("shcore", use_last_error=True)
    user.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    user.MonitorFromPoint.restype = wt.HMONITOR

    def probe():
        monitor = user.MonitorFromPoint(wt.POINT(0, 0), 1)  # MONITOR_DEFAULTTOPRIMARY
        dx, dy = wt.UINT(), wt.UINT()
        if not monitor or shcore.GetDpiForMonitor(monitor, 0, c.byref(dx), c.byref(dy)) != 0 or not dx.value:
            raise OSError("Display scale unavailable")  # MDT_EFFECTIVE_DPI above
        return dx.value / 96

    return _physical(user, probe)


_SM_CXSCREEN, _SM_CYSCREEN = 0, 1
_SRCCOPY, _CAPTUREBLT = 0x00CC0020, 0x40000000
_DIB_RGB_COLORS = 0


class _BitmapInfoHeader(c.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


def bgrx_image(raw, width, height, stride=None):
    """RGB image from top-down 32-bit BGRX rows (a GDI DIB section). Copies the pixels."""
    from PIL import Image

    return Image.frombytes("RGB", (width, height), raw, "raw", "BGRX", stride or width * 4, 1)


def _gdi():
    if sys.platform != "win32":
        raise OSError("GDI requires Windows")
    gdi = c.WinDLL("gdi32", use_last_error=True)
    gdi.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi.CreateCompatibleDC.restype = wt.HDC
    gdi.CreateDIBSection.argtypes = [wt.HDC, c.c_void_p, wt.UINT, c.POINTER(c.c_void_p), wt.HANDLE, wt.DWORD]
    gdi.CreateDIBSection.restype = wt.HBITMAP
    gdi.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi.SelectObject.restype = wt.HGDIOBJ
    gdi.BitBlt.argtypes = [wt.HDC, c.c_int, c.c_int, c.c_int, c.c_int, wt.HDC, c.c_int, c.c_int, wt.DWORD]
    gdi.BitBlt.restype = wt.BOOL
    gdi.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi.DeleteDC.argtypes = [wt.HDC]
    return gdi


def blit_image(gdi, src, x, y, width, height, rop=_SRCCOPY | _CAPTUREBLT):
    """Copy ``width x height`` pixels at (x, y) of device context ``src`` into an RGB image.

    One BitBlt into a top-down 32-bit DIB section, then one BGRX->RGB conversion:
    no PNG encode/decode, no IPC. Raises OSError when GDI refuses (secure desktop,
    disconnected session); the caller falls back to the driver."""
    if width <= 0 or height <= 0:
        raise OSError("Empty capture area")
    header = _BitmapInfoHeader(c.sizeof(_BitmapInfoHeader), width, -height, 1, 32, 0)  # BI_RGB, top-down
    bits = c.c_void_p()
    mem = gdi.CreateCompatibleDC(src)
    if not mem:
        raise OSError("Capture context unavailable")
    bitmap = old = None
    try:
        bitmap = gdi.CreateDIBSection(src, c.byref(header), _DIB_RGB_COLORS, c.byref(bits), None, 0)
        if not bitmap or not bits.value:
            raise OSError("Capture buffer unavailable")
        old = gdi.SelectObject(mem, bitmap)
        if not gdi.BitBlt(mem, 0, 0, width, height, src, x, y, rop):
            raise OSError("Screen copy refused")
        gdi.GdiFlush()
        raw = (c.c_char * (width * height * 4)).from_address(bits.value)
        return bgrx_image(raw, width, height)  # copied before the section is freed
    finally:
        if old:
            gdi.SelectObject(mem, old)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(mem)


def primary_size():
    """Primary display size in physical pixels: the cua-driver ``get_screen_size`` space."""
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    user = _user32()
    size = _physical(user, lambda: (user.GetSystemMetrics(_SM_CXSCREEN), user.GetSystemMetrics(_SM_CYSCREEN)))
    if size[0] <= 0 or size[1] <= 0:
        raise OSError("Display size unavailable")
    return size


def primary_capture():
    """Primary display pixels at physical resolution (the composited desktop, as PrtScn sees it).

    Runs in a Per-Monitor V2 thread context so a 150% 4K display yields 3840x2160 and
    not a virtualized 2560x1440 copy; the primary monitor's origin is (0, 0) by definition."""
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    user, gdi = _user32(), _gdi()
    user.GetDC.argtypes = [wt.HWND]
    user.GetDC.restype = wt.HDC
    user.ReleaseDC.argtypes = [wt.HWND, wt.HDC]

    def grab():
        width, height = user.GetSystemMetrics(_SM_CXSCREEN), user.GetSystemMetrics(_SM_CYSCREEN)
        screen = user.GetDC(None)
        if not screen:
            raise OSError("Screen context unavailable")
        try:
            return blit_image(gdi, screen, 0, 0, width, height)
        finally:
            user.ReleaseDC(None, screen)

    return _physical(user, grab)


_GUI_INMENUMODE, _GUI_POPUPMENUMODE = 0x04, 0x10


def _menu_owner(user, root):
    """Top-level window whose thread opened the native menu ``root``; None for any other window.

    A Win32 popup menu (class ``#32768``) has no window owner: GA_ROOTOWNER returns the menu
    itself. Its owner is recorded only in the menu thread's GUITHREADINFO.hwndMenuOwner while
    that thread is in menu mode."""
    name = c.create_unicode_buffer(16)
    if not user.GetClassNameW(wt.HWND(root), name, len(name)) or name.value != "#32768":
        return None
    tid = user.GetWindowThreadProcessId(wt.HWND(root), None)
    info = _ThreadInfo()
    info.size = c.sizeof(info)
    if not tid or not user.GetGUIThreadInfo(tid, c.byref(info)):
        return None
    menu_owner = info.rest[1]  # hwndMenuOwner (rest = capture, menu owner, move/size, caret)
    if not info.flags & (_GUI_INMENUMODE | _GUI_POPUPMENUMODE) or not menu_owner:
        return None
    return int(user.GetAncestor(wt.HWND(menu_owner), _GA_ROOT) or menu_owner)


_WS_POPUP, _WS_CAPTION = 0x80000000, 0x00C00000


def _thread_popup(user, hwnd, owner):
    """True when unowned top-level ``hwnd`` is a captionless popup of ``owner``'s GUI thread.

    Shell and XAML context menus (the desktop's and File Explorer's) are such popups: no window
    owner, created by the thread that owns the window they belong to. A same-thread sibling
    document has a caption and never qualifies."""
    if int(hwnd) == int(owner):
        return False
    tid = user.GetWindowThreadProcessId(wt.HWND(int(hwnd)), None)
    if not tid or tid != user.GetWindowThreadProcessId(wt.HWND(int(owner)), None):
        return False
    style = user.GetWindowLongW(wt.HWND(int(hwnd)), -16) & 0xFFFFFFFF  # GWL_STYLE
    return bool(style & _WS_POPUP) and not style & _WS_CAPTION


def popup_of(hwnd, owner):
    """``hwnd`` is an open menu or flyout belonging to top-level ``owner`` (Windows only)."""
    if sys.platform != "win32":
        return False
    user = _user32()
    return _menu_owner(user, int(hwnd)) == int(owner) or _thread_popup(user, int(hwnd), int(owner))


def point_owner(x, y):
    """What a physical-pixel click at (x, y) would hit, as the driver resolves it.

    Returns ``{"window_id", "pid", "root_owner", "foreground"}``. cua-driver's
    desktop-scope click uses WindowFromPoint + GA_ROOT; this mirrors it so the
    caller can refuse a point covered by another window before dispatch. An open
    native menu reports the window that opened it as ``root_owner``.
    """
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    user = _user32()

    def probe():
        hit = user.WindowFromPoint(wt.POINT(int(x), int(y)))
        if not hit:
            raise OSError("No window at point")
        root = user.GetAncestor(hit, _GA_ROOT) or hit
        owner = user.GetAncestor(root, _GA_ROOTOWNER) or root
        fg = user.GetForegroundWindow()
        if int(owner) == int(root):
            owner = _menu_owner(user, int(root)) or (
                fg if fg and _thread_popup(user, int(root), int(fg)) else owner)
        # HWND restype is c_void_p: ctypes returns a plain int or None.
        return {
            "window_id": int(root or 0),
            "pid": _window_pid(user, root),
            "root_owner": int(owner or 0),
            "foreground": int(fg or 0),
        }

    return _physical(user, probe)


_MOUSE_MOVE, _MOUSE_LEFTDOWN, _MOUSE_LEFTUP = 0x0001, 0x0002, 0x0004
_MOUSE_RIGHTDOWN, _MOUSE_RIGHTUP = 0x0008, 0x0010
_MOUSE_VIRTUALDESK, _MOUSE_ABSOLUTE = 0x4000, 0x8000
_SM_XVIRTUALSCREEN = 76  # .. 79: x, y, width, height of the virtual desktop


def mouse_events(x, y, count, desk, button="left"):
    """(dx, dy, flags) SendInput records for ``count`` clicks of ``button`` at physical (x, y).

    Only the move carries absolute coordinates, normalized over the virtual desktop
    ``desk = (left, top, width, height)``."""
    def absolute(offset, extent):
        # SendInput divides 65536 values into pixel intervals. Aim at the
        # midpoint, not the leading edge (which can truncate one pixel low).
        return min(65535, max(0, ((2 * offset + 1) * 32768 + (extent - 1) // 2) // max(1, extent)))

    left, top, width, height = desk
    nx = absolute(int(x) - left, width)
    ny = absolute(int(y) - top, height)
    move = (nx, ny, _MOUSE_MOVE | _MOUSE_ABSOLUTE | _MOUSE_VIRTUALDESK)
    down, up = (_MOUSE_RIGHTDOWN, _MOUSE_RIGHTUP) if button == "right" else (_MOUSE_LEFTDOWN, _MOUSE_LEFTUP)
    return [move, (0, 0, down), (0, 0, up)] * max(1, int(count))


def _inject_mouse(events):  # pragma: no cover - needs Windows
    class MOUSEINPUT(c.Structure):
        _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", c.c_size_t)]

    class _U(c.Union):
        _fields_ = [("mi", MOUSEINPUT), ("pad", c.c_byte * 32)]

    class INPUT(c.Structure):
        _fields_ = [("type", wt.DWORD), ("u", _U)]

    arr = (INPUT * len(events))()
    for i, (dx, dy, flags) in enumerate(events):
        arr[i].type = 0  # INPUT_MOUSE
        arr[i].u.mi = MOUSEINPUT(dx, dy, 0, flags, 0, 0)
    return c.windll.user32.SendInput(len(events), arr, c.sizeof(INPUT))


def _virtual_desk():  # pragma: no cover - needs Windows
    user = _user32()
    return _physical(user, lambda: tuple(user.GetSystemMetrics(_SM_XVIRTUALSCREEN + i) for i in range(4)))


def send_click(wid, pid, x, y, count, guard, popup, user=None, inject=None, desk=None, button="left"):
    """Click at physical (x, y) into ``popup``, an open menu of the verified foreground ``wid``.

    The driver's desktop-scope click first forces its hit window to the foreground. A menu is
    never the foreground window, and taking foreground from its owner ends menu mode, so the
    menu vanished before the click. Here the owner keeps the foreground and the click is plain
    system input at the point, which the open menu receives. Never resent."""
    def checked():
        if point_owner(x, y)["window_id"] != popup:
            raise ValueError("Target changed")  # the menu closed or moved: nothing sent
        guard()

    events = mouse_events(x, y, count, desk or _virtual_desk(), button)
    return _deliver(wid, pid, events, checked, user, inject or _inject_mouse, "Click not confirmed")


def _bounds(user, dwm, h):
    """Physical-pixel extent ``(left, top, right, bottom, framed)`` of a top-level window.

    The union of GetWindowRect and the DWM extended frame: whichever reaches further wins,
    so an invisible resize border or a frame that disagrees with the window rect never
    shrinks the area. ``framed`` is False when DWM gave no frame; such a window's extent
    is only the window rect and the caller must not rely on it."""
    rect = wt.RECT()
    if not user.GetWindowRect(h, c.byref(rect)):
        raise OSError("Window geometry unavailable")
    left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
    frame = wt.RECT()
    framed = dwm.DwmGetWindowAttribute(h, _DWMWA_EXTENDED_FRAME_BOUNDS, c.byref(frame), c.sizeof(frame)) == 0
    if framed:
        left, top = min(left, frame.left), min(top, frame.top)
        right, bottom = max(right, frame.right), max(bottom, frame.bottom)
    return left, top, right, bottom, framed


def desktop_windows(*, minimized=False, geometry=False):
    """Visible top-level windows, frontmost first.

    ``geometry=True`` reads every window in a Per-Monitor V2 thread context and adds
    ``bounds`` (physical union of GetWindowRect and the DWM frame, as ``(l, t, r, b)``),
    ``framed`` and ``root_owner``. A window whose geometry cannot be read fails the walk."""
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    if geometry:
        user = _user32()
        return _physical(user, lambda: _desktop_windows(user, minimized, True))
    return _desktop_windows(c.WinDLL("user32", use_last_error=True), minimized, False)


def _desktop_windows(user, minimized, geometry):
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    kernel = c.WinDLL("kernel32", use_last_error=True)
    dwm = c.WinDLL("dwmapi", use_last_error=True)
    kernel.OpenProcess.restype = wt.HANDLE
    rows = []
    names = {}
    errors = []

    def app_name(pid):
        if pid not in names:
            handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return ""
            try:
                path = c.create_unicode_buffer(32768)
                size = wt.DWORD(len(path))
                if not kernel.QueryFullProcessImageNameW(wt.HANDLE(handle), 0, path, c.byref(size)):
                    return ""
                names[pid] = ntpath.basename(path.value)
            finally:
                kernel.CloseHandle(wt.HANDLE(handle))
        return names[pid]

    def inspect(hwnd):
        h = wt.HWND(hwnd)
        if not user.IsWindowVisible(h) or bool(user.IsIconic(h)) != minimized:
            return
        # Console proxies can have WS_VISIBLE but no pixels. Check physical
        # bounds, not the host process, title or window class.
        rect = wt.RECT()
        if user.GetWindowRect(h, c.byref(rect)) and (rect.right <= rect.left or rect.bottom <= rect.top):
            return
        cloak = wt.DWORD()
        if dwm.DwmGetWindowAttribute(h, 14, c.byref(cloak), c.sizeof(cloak)) == 0 and cloak.value:
            return
        pid = wt.DWORD()
        if not user.GetWindowThreadProcessId(h, c.byref(pid)):
            raise OSError("Window changed during enumeration")
        title = c.create_unicode_buffer(32768)
        user.GetWindowTextW(h, title, len(title))
        name = app_name(pid.value)
        if not name:
            raise OSError("Window identity unavailable")
        # Skip non-activating overlays and the desktop shell for tab lookup only.
        cls = c.create_unicode_buffer(256)
        user.GetClassNameW(h, cls, len(cls))
        can_focus = not (user.GetWindowLongW(h, -20) & 0x08000000) and cls.value not in {"Progman", "WorkerW"}
        row = dict(window_id=hwnd, pid=pid.value, title=title.value, app_name=name, can_focus=can_focus,
                   off_screen=False, z_index=-len(rows))
        if geometry:
            *extent, row["framed"] = _bounds(user, dwm, h)
            row["bounds"] = tuple(extent)
            owner = user.GetAncestor(h, _GA_ROOTOWNER)
            row["root_owner"] = int(owner or hwnd)
        rows.append(row)

    @c.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _):
        try:
            inspect(hwnd)
            return True
        except Exception as exc:  # health: allow BLE001 -- re-raised outside the ctypes callback, where Python can propagate it
            errors.append(exc)  # ctypes callbacks must not swallow a partial enumeration
            return False

    if not user.EnumWindows(visit, 0) or errors or not rows:
        raise OSError("Window discovery incomplete") from (errors[0] if errors else None)
    return rows
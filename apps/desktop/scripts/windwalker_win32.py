"""Fresh Win32 top-level window metadata for Windwalker. No UIA tree walks.

A hung accessibility provider can cost two seconds per list_windows invocation.
We need repeated independent snapshots around each frame and input, not a cache.
UIA remains responsible for control selection and input via the desktop driver.
"""

import ctypes as c
from ctypes import wintypes as wt
import ntpath
import sys


def desktop_windows():
    if sys.platform != "win32":
        raise OSError("Windows desktop required")
    user = c.WinDLL("user32", use_last_error=True)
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
        if not user.IsWindowVisible(h) or user.IsIconic(h):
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
        rows.append(dict(window_id=hwnd, pid=pid.value, title=title.value, app_name=name,
                         off_screen=False, z_index=-len(rows)))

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

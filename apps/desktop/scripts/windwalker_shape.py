"""Isolate Xlib: a HUD destroyed mid-query can trigger a fatal BadWindow error."""

import json
import sys


def x11_input_shape(wid):
    """The window's X input-shape rects (window-local), or None when unshaped/unknown.

    A transparent overlay (the Linux HUD) narrows its input shape to what it
    paints; a point outside these rects reaches the window below. Any failure
    answers None, which callers treat as the full rectangle (fail closed).
    """
    try:
        import ctypes
        import ctypes.util

        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xext = ctypes.CDLL(ctypes.util.find_library("Xext") or "libXext.so.6")
    except OSError:
        return None

    class XRect(ctypes.Structure):
        _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                    ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]

    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XFree.argtypes = [ctypes.c_void_p]
    xext.XShapeQueryExtension.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
    xext.XShapeGetRectangles.restype = ctypes.POINTER(XRect)
    xext.XShapeGetRectangles.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                         ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return None
    try:
        ev, er = ctypes.c_int(), ctypes.c_int()
        if not xext.XShapeQueryExtension(dpy, ctypes.byref(ev), ctypes.byref(er)):
            return None
        out = []
        for kind in (0, 2):  # ShapeBounding, ShapeInput: effective input = both
            count, order = ctypes.c_int(), ctypes.c_int()
            ptr = xext.XShapeGetRectangles(dpy, int(wid), kind, ctypes.byref(count), ctypes.byref(order))
            if not ptr:
                return None
            out.append([(r.x, r.y, r.width, r.height) for r in ptr[: count.value]])
            x11.XFree(ptr)
        return out
    finally:
        x11.XCloseDisplay(dpy)


if __name__ == "__main__":
    print(json.dumps(x11_input_shape(int(sys.argv[1]))))

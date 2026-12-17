"""Run Xlib in a child so a window closing cannot terminate the worker."""

import json
import sys
import time


def x11_ping(wid, timeout, check):
    """_NET_WM_PING round trip to ``wid`` on $DISPLAY.

    Returns seconds to the reply, None when the window cannot be asked (no display, no
    ping support) and False on timeout. ``check`` runs between waits and may raise to
    cancel. A client answers only after the input events queued before the ping.
    """
    import ctypes as C
    import select

    class ClientMessage(C.Structure):
        _fields_ = [("type", C.c_int), ("serial", C.c_ulong), ("send_event", C.c_int),
                    ("display", C.c_void_p), ("window", C.c_ulong),
                    ("message_type", C.c_ulong), ("format", C.c_int), ("l", C.c_long * 5)]

    class XEvent(C.Union):
        _fields_ = [("type", C.c_int), ("xclient", ClientMessage), ("pad", C.c_long * 24)]

    try:
        X = C.CDLL("libX11.so.6")
    except OSError:
        return None
    X.XOpenDisplay.restype = C.c_void_p
    X.XOpenDisplay.argtypes = [C.c_char_p]
    for name, args in (
        ("XDefaultRootWindow", [C.c_void_p]), ("XInternAtom", [C.c_void_p, C.c_char_p, C.c_int]),
        ("XSelectInput", [C.c_void_p, C.c_ulong, C.c_long]), ("XFlush", [C.c_void_p]),
        ("XSendEvent", [C.c_void_p, C.c_ulong, C.c_int, C.c_long, C.POINTER(XEvent)]),
        ("XPending", [C.c_void_p]), ("XNextEvent", [C.c_void_p, C.POINTER(XEvent)]),
        ("XGetWMProtocols", [C.c_void_p, C.c_ulong, C.POINTER(C.POINTER(C.c_ulong)), C.POINTER(C.c_int)]),
        ("XFree", [C.c_void_p]), ("XCloseDisplay", [C.c_void_p]),
        ("XConnectionNumber", [C.c_void_p]),
    ):
        getattr(X, name).argtypes = args
    X.XDefaultRootWindow.restype = X.XInternAtom.restype = C.c_ulong
    d = X.XOpenDisplay(None)
    if not d:
        return None
    try:
        protocols = X.XInternAtom(d, b"WM_PROTOCOLS", 0)
        ping = X.XInternAtom(d, b"_NET_WM_PING", 0)
        atoms, n = C.POINTER(C.c_ulong)(), C.c_int()
        if not X.XGetWMProtocols(d, wid, C.byref(atoms), C.byref(n)):
            return None
        supported = any(atoms[i] == ping for i in range(n.value))
        X.XFree(atoms)
        if not supported:
            return None
        # The pong goes to the root window; listen there before asking.
        X.XSelectInput(d, X.XDefaultRootWindow(d), 1 << 19)  # SubstructureNotifyMask
        stamp = (time.monotonic_ns() // 1_000_000) & 0x7FFFFFFF or 1
        ev = XEvent()
        ev.xclient.type, ev.xclient.window = 33, wid  # ClientMessage
        ev.xclient.message_type, ev.xclient.format = protocols, 32
        ev.xclient.l[0], ev.xclient.l[1], ev.xclient.l[2] = ping, stamp, wid
        X.XSendEvent(d, wid, 0, 0, C.byref(ev))
        X.XFlush(d)
        start = time.monotonic()
        fd = X.XConnectionNumber(d)
        while True:
            while X.XPending(d):
                X.XNextEvent(d, C.byref(ev))
                c = ev.xclient
                if ev.type == 33 and c.message_type == protocols and c.l[0] == ping and c.l[1] == stamp:
                    return time.monotonic() - start
            check()
            left = timeout - (time.monotonic() - start)
            if left <= 0:
                return False
            select.select([fd], [], [], min(left, 0.1))
    finally:
        X.XCloseDisplay(d)


if __name__ == "__main__":
    print(json.dumps(x11_ping(int(sys.argv[1]), float(sys.argv[2]), lambda: None)))

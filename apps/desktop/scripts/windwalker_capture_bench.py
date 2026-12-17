"""Windwalker frame-capture latency benchmark: synthetic and offscreen pixels only.

Never reads the real screen and never writes or prints pixels: it only prints timings.

    python -m apps.desktop.scripts.windwalker_capture_bench [--size 3840x2160] [--runs 15]

Legs (all run through ``NativeScreen.grab``, so DPI/size checks, thumbnailing, the
full-resolution detail copy and JPEG encoding are the production code):

* ``driver_decode``  - the previous path's worker-side cost: base64 + PNG decode of a frame the
  driver already encoded. ``png_encode`` estimates the driver-side encode separately (Pillow,
  not the driver's encoder) and IPC is not included, so the real old path is slower still.
* ``fast_synthetic`` - the new path fed a synthetic BGRX buffer (conversion + grab), any OS.
* ``fast_gdi_offscreen`` - Windows only: the real ``blit_image`` GDI code (CreateDIBSection +
  BitBlt + BGRX conversion) copying from an offscreen memory DC filled with synthetic pixels.
  The screen DC is never opened.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import statistics
import sys
import time
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw

from . import windwalker_native as native
from .windwalker_native import NativeScreen
from .windwalker_win32 import bgrx_image


def synthetic_desktop(size):
    """Flat panels, text-like stripes and one noisy photo-like region (rough desktop entropy)."""
    w, h = size
    im = Image.new("RGB", size, (32, 36, 44))
    d = ImageDraw.Draw(im)
    d.rectangle((w // 10, h // 10, w * 7 // 10, h * 9 // 10), fill=(250, 250, 250))
    for y in range(h // 10 + 20, h * 9 // 10, 28):
        for x in range(w // 10 + 30, w * 7 // 10 - 60, 90):
            d.rectangle((x, y, x + 60 + (x * 7 + y) % 25, y + 12), fill=(30 + y % 40, 30, 30))
    noise = Image.effect_noise((w // 4, h // 3), 64).convert("RGB")
    im.paste(noise, (w * 3 // 4 - 20, h // 5))
    return im


class BenchScreen(NativeScreen):
    def __init__(self, size, png_b64=None):
        self.native_size = None
        self.b = SimpleNamespace(
            call_tool=lambda name, args, timeout=0: {"structuredContent": {"width": size[0], "height": size[1]}},
            capture=lambda mode, **k: SimpleNamespace(png_b64=png_b64, elements=[]),
        )


def timed(fn, runs):
    fn()  # warm-up (imports, allocator)
    out = []
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    out.sort()
    return {
        "median_ms": round(statistics.median(out), 1),
        "p95_ms": round(out[min(len(out) - 1, int(len(out) * 0.95))], 1),
        "min_ms": round(out[0], 1),
    }


def offscreen_source(gdi, image):
    """Memory DC holding ``image`` (never the screen). Returns (dc, cleanup)."""
    import ctypes as c

    from .windwalker_win32 import _BitmapInfoHeader

    w, h = image.size
    header = _BitmapInfoHeader(c.sizeof(_BitmapInfoHeader), w, -h, 1, 32, 0)
    bits = c.c_void_p()
    dc = gdi.CreateCompatibleDC(None)
    bitmap = gdi.CreateDIBSection(dc, c.byref(header), 0, c.byref(bits), None, 0)
    if not dc or not bitmap or not bits.value:
        raise OSError("Offscreen surface unavailable")
    raw = image.tobytes("raw", "BGRX")
    c.memmove(bits.value, raw, len(raw))
    old = gdi.SelectObject(dc, bitmap)

    def cleanup():
        gdi.SelectObject(dc, old)
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)

    return dc, cleanup


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--size", default="3840x2160")
    p.add_argument("--runs", type=int, default=15)
    a = p.parse_args(argv)
    size = tuple(int(v) for v in a.size.lower().split("x"))
    desk = synthetic_desktop(size)
    result = {"size": list(size), "runs": a.runs, "platform": sys.platform, "legs": {}}

    def encode():
        buf = io.BytesIO()
        desk.save(buf, "PNG")
        return base64.b64encode(buf.getvalue()).decode()

    result["legs"]["png_encode_estimate"] = timed(encode, max(3, a.runs // 3))
    png_b64 = encode()

    slow = BenchScreen(size, png_b64)
    with mock.patch.dict("os.environ", {"HUD_WINDWALKER_GDI_CAPTURE": "0"}):
        result["legs"]["driver_decode"] = timed(lambda: (setattr(slow, "native_size", None), slow.grab()), a.runs)

    raw = desk.tobytes("raw", "BGRX")
    fast = BenchScreen(size)
    with mock.patch.object(native, "_fast_capture", lambda: bgrx_image(raw, *size)), \
            mock.patch.object(native, "_fast_size", lambda: size):
        result["legs"]["fast_synthetic"] = timed(fast.grab, a.runs)
        assert fast.size == size and fast.native_size == size

    if sys.platform == "win32":
        from .windwalker_win32 import _gdi, blit_image

        gdi = _gdi()
        dc, cleanup = offscreen_source(gdi, desk)
        try:
            result["legs"]["gdi_blit_only"] = timed(lambda: blit_image(gdi, dc, 0, 0, *size), a.runs)
            gdi_screen = BenchScreen(size)
            with mock.patch.object(native, "_fast_capture", lambda: blit_image(gdi, dc, 0, 0, *size)), \
                    mock.patch.object(native, "_fast_size", lambda: size):
                result["legs"]["fast_gdi_offscreen"] = timed(gdi_screen.grab, a.runs)
                assert gdi_screen.size == size
        finally:
            cleanup()
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

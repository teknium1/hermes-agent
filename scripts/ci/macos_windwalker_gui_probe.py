"""Throwaway macOS runner probe: Windwalker native backend against a disposable TextEdit doc.

Prints one ``RESULT {json}`` line per stage. No secrets, no model calls, no uploads.
Run from the repo root with PYTHONPATH=$GITHUB_WORKSPACE on a disposable macOS guest.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess as sp
import sys
import time
import traceback

SENTINEL = "windwalker-mac-qa-7319"
results: dict = {}


def out(stage, **kw):
    results[stage] = kw
    print("RESULT " + json.dumps({"stage": stage, **kw}, default=str), flush=True)


DOC = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "windwalker-qa.txt")


def textedit_text():
    # Independent effect readback: the saved file (AppleEvents to TextEdit block on a TCC prompt).
    with open(DOC, encoding="utf-8") as f:
        return f.read().strip()


def save():
    b = _B[0]
    b.key(__import__("apps.desktop.scripts.windwalker_native", fromlist=["x"]).translate_key("ctrl+s", "darwin"))
    time.sleep(2.0)


_B: list = []


def main() -> int:
    os.environ["HUD_OWNER_PID"] = str(os.getpid())
    out("host", platform=sys.platform, mac_ver=__import__("platform").mac_ver()[0],
        machine=__import__("platform").machine())

    # Disposable target: new untitled TextEdit document, frontmost.
    with open(DOC, "w", encoding="utf-8") as f:
        f.write("seed-text\n")
    r = sp.run(["open", "-a", "TextEdit", DOC], capture_output=True, text=True, timeout=30, check=False)
    time.sleep(4)
    pid = sp.run(["pgrep", "-x", "TextEdit"], capture_output=True, text=True, check=False).stdout.split()
    out("textedit_open", rc=r.returncode, err=r.stderr.strip()[:200], pids=pid)

    from apps.desktop.scripts import windwalker_native as wn
    from apps.desktop.scripts.live_hud import start_driver

    try:
        from tools.computer_use.permissions import computer_use_status
        st = computer_use_status()
        out("permissions", **{k: st.get(k) for k in ("installed", "accessibility", "screen_recording", "ready", "error")})
    except Exception as e:
        out("permissions", error=repr(e)[:300])

    try:
        b = start_driver()
        _B.append(b)
        out("driver_start", ok=True, cls=type(b).__name__)
    except Exception as e:
        out("driver_start", ok=False, error=repr(e)[:400], tb=traceback.format_exc()[-800:])
        try:
            from apps.desktop.scripts.live_hud import driver_failure
            out("user_notice", text=driver_failure(e))
        except Exception as e2:
            out("user_notice", error=repr(e2)[:200])
        # Diagnostic only: what the ungranted driver says to the cursor-timing request.
        try:
            from tools.computer_use.cua_backend import CuaDriverBackend
            d = CuaDriverBackend()
            d.start()
            try:
                r = d.call_tool("set_agent_cursor_motion",
                                {"timing": "fixed", "glide_duration_ms": 1, "dwell_after_click_ms": 0})
                out("motion_raw", ok=True, result=json.dumps(r, default=str)[:600])
            except Exception as e3:
                out("motion_raw", ok=False, error=repr(e3)[:400])
            finally:
                d.stop()
        except Exception as e4:
            out("motion_raw", ok=False, error=repr(e4)[:400])
        return 1

    try:
        pf = wn.preflight(b)
        out("preflight", supported=pf["supported"], reason=pf["reason"], caps=pf["capabilities"])
    except Exception as e:
        out("preflight", error=repr(e)[:400])


    class Probe(wn.NativeScreen):
        pass

    s = Probe()
    s.b = b
    for name, fn in (
        ("screen_size", s.screen_size),
        ("focused_app", lambda: {**(s.focused() or {}), "textedit_pids": pid}),
        ("frontmost", lambda: {k: s.frontmost().get(k) for k in ("app_name", "pid", "window_id", "z_index")}),
        ("current", s.current),
        ("visible_count", lambda: len(s.visible())),
    ):
        try:
            out(name, ok=True, value=fn())
        except Exception as e:
            out(name, ok=False, error=repr(e)[:300])

    # Capture: nonblank pixel check (image never leaves the runner).
    try:
        from PIL import Image, ImageStat

        c = b.capture(mode="vision", app="screen")
        im = Image.open(io.BytesIO(base64.b64decode(c.png_b64 or ""))).convert("L")
        st = ImageStat.Stat(im)
        out("capture", ok=True, size=im.size, mean=round(st.mean[0], 1), stddev=round(st.stddev[0], 1),
            nonblank=st.stddev[0] > 2.0)
    except Exception as e:
        out("capture", ok=False, error=repr(e)[:300])

    # Input: type through the driver's foreground path, then read back via AppleScript (independent effect).
    before = textedit_text()
    try:
        res = b.type_text(SENTINEL, delivery_mode="foreground") if "delivery_mode" in b.type_text.__code__.co_varnames else b.type_text(SENTINEL)
        out("type_text", ok=True, result=str(res)[:300])
    except Exception as e:
        out("type_text", ok=False, error=repr(e)[:300])
    time.sleep(1.0)
    save()
    after = textedit_text()
    out("type_effect", before=before, after=after, verified=SENTINEL in after and SENTINEL not in before)

    # Key translation path: Windwalker ctrl+a -> cmd+a, then type replacement; must replace, not append.
    try:
        b.key(wn.translate_key("ctrl+a", "darwin"))
        time.sleep(0.5)
        b.type_text("replaced-ok")
        time.sleep(1.0)
        save()
        final = textedit_text()
        out("select_all_replace", key=wn.translate_key("ctrl+a", "darwin"), text=final,
            verified=final == "replaced-ok")
    except Exception as e:
        out("select_all_replace", ok=False, error=repr(e)[:300])

    for p_ in pid:
        sp.run(["kill", p_], check=False)
    print("SUMMARY " + json.dumps({k: v.get("verified", v.get("ok")) for k, v in results.items()}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

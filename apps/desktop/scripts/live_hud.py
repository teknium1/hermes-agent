"""Local Live HUD prototype. Only the dedicated Desktop child runs this module."""

import json
import os
from pathlib import Path
import shutil
import sys

def gemini_key():
    """Read only this Desktop profile. Never pass the key to the renderer or driver."""
    from dotenv import dotenv_values
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    values = dotenv_values(home / ".env", interpolate=False)
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = (values.get(name) or "").strip()
        if value.isascii() and value.replace("-", "").replace("_", "").isalnum():
            return value
    if sys.platform == "win32":
        sealed = home / "windwalker-gemini.dpapi"
        if sealed.is_file():
            try:
                import pywintypes
                import win32crypt
            except ImportError:
                return None
            try:
                return win32crypt.CryptUnprotectData(sealed.read_bytes(), None, None, None, 1)[1].decode("ascii")
            except (OSError, ValueError, pywintypes.error):
                return None
    return None


def driver_settings(
    platform: str, seat: str
) -> tuple[dict[str, str], dict[str, object]]:
    if platform == "linux" and seat == "x11":
        return {"CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS": "0"}, {}
    if platform in {"win32", "darwin"}:
        return {}, {
            "timing": "fixed",
            "glide_duration_ms": 1,
            "dwell_after_click_ms": 0,
        }
    return {}, {}


def prepare_windows_driver():
    # Desktop can launch the base interpreter with the managed venv on PYTHONPATH.
    # That finds MCP but skips pywin32.pth, so MCP dies before it can signal ready.
    import importlib.util
    import site
    from importlib.metadata import PackageNotFoundError, distribution

    if importlib.util.find_spec("pywintypes") is None:
        try:
            site.addsitedir(str(distribution("pywin32").locate_file("")))
        except PackageNotFoundError as exc:
            raise ImportError("Missing pywin32", name="pywin32") from exc
    import pywintypes


def start_driver():
    # Only for the private worker with independent effects/focus verification.
    if sys.platform == "win32":
        prepare_windows_driver()
    from tools.computer_use.cua_backend import CuaDriverBackend

    environment, motion = driver_settings(
        sys.platform, os.getenv("XDG_SESSION_TYPE") or ("x11" if not use_native_screen() and os.getenv("DISPLAY") else "")
    )
    os.environ.update(environment)

    class MacHUDDriver(CuaDriverBackend):
        # Only the HUD verifies the next frame itself. Keep the driver's detached
        # window watch and normal snapshot/target checks. Never retry an input.
        def _action(self, name, args, *, inject_session=True):
            if (
                name == "click"
                and "element_index" in args
                and self._session.supports_input_property(name, "post_action_wait")
            ):
                args = {**args, "post_action_wait": "none"}
            return super()._action(name, args, inject_session=inject_session)

    driver = MacHUDDriver() if sys.platform == "darwin" else CuaDriverBackend()
    driver.start()
    try:
        # Host gaps (missing macOS grants) first: without them the driver cannot
        # apply cursor motion either, and that failure would hide the real cause.
        if use_native_screen():
            from .windwalker_native import preflight

            result = preflight(driver)
            if not result["supported"]:
                raise RuntimeError(result["reason"])
        if motion:
            result = driver.call_tool("set_agent_cursor_motion", motion)
            if (
                result.get("structuredContent", {})
                .get("motion", {})
                .get("glide_duration_ms")
                != 1
            ):
                raise RuntimeError("Live cursor timing unavailable")
        return driver
    except BaseException:
        driver.stop()
        raise


def use_native_screen():
    return sys.platform in ("darwin", "win32") or (
        sys.platform == "linux" and os.getenv("WAYLAND_DISPLAY", "") != ""
    )


X11_TOOLS = ("wmctrl", "xdotool", "xprop", "xrandr")


def xwayland_server() -> bool | None:
    """Whether $DISPLAY is Xwayland (a Wayland desktop), from the server itself.

    Environment variables are inherited and easily stripped; the XWAYLAND
    extension is not. None when the display cannot be probed.
    """
    import ctypes
    import ctypes.util

    name = ctypes.util.find_library("X11")
    if not name:
        return None
    try:
        x11 = ctypes.CDLL(name)
    except OSError:
        return None
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XQueryExtension.argtypes = [ctypes.c_void_p, ctypes.c_char_p] + [ctypes.POINTER(ctypes.c_int)] * 3
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        return None
    try:
        out = [ctypes.c_int() for _ in range(3)]
        return bool(x11.XQueryExtension(display, b"XWAYLAND", *map(ctypes.byref, out)))
    finally:
        x11.XCloseDisplay(display)


def notify(text: str) -> None:
    # windwalker.emit's wire shape, for refusals before that module can load.
    try:
        print(json.dumps({"kind": "error", "text": text}), flush=True)
    except (OSError, ValueError):
        pass


def missing_component(exc: ImportError) -> str:
    return f"Windwalker is missing a component ({exc.name or 'unknown'}) · update or reinstall Hermes"


def driver_failure(exc: BaseException) -> str:
    """A start-up refusal the user can act on; unknown causes never leak raw exception text."""
    text = str(exc)
    if "Accessibility and Screen Recording" in text or "not granted to CuaDriver" in text:
        grants = " and ".join(name for name in ("Accessibility", "Screen Recording") if name in text)
        if grants:
            return f"Allow {grants} for CuaDriver in System Settings › Privacy & Security, then start Windwalker again"
    if isinstance(exc, ImportError):
        return missing_component(exc)
    if isinstance(exc, PermissionError):
        return "The system denied desktop control · check Hermes permissions and start again"
    if "Wayland" in text:
        return "This Wayland session cannot share the desktop yet · use an X11 session"
    if isinstance(exc, FileNotFoundError) or any(
        mark in text for mark in ("cua-driver", "computer-use", "tool list")
    ):
        return "Desktop control driver unavailable · run `hermes computer-use install`, then start again"
    return "Desktop control could not start · restart Hermes and try again"


def seat_problem() -> str | None:
    """None when this seat may run the worker. '' refuses silently (the caller is not
    the consented Desktop parent); any other text is a host gap that parent may show."""
    if not __debug__ or not os.getenv("HUD_OWNER_PID", "").isdigit():
        return ""
    if os.getenv("HUD_QA"):
        qa = Path(os.environ["HUD_QA"]).resolve()
        seat = os.getenv("HUD_QA_SEAT", "")
        if not (
            seat.startswith(":") and seat[1:].isdigit() and seat == os.getenv("DISPLAY")
        ):
            return ""
        authority = qa.parent / "rig" / "run" / ("xauth-" + seat[1:])
        admitted = (
            sys.platform == "linux"
            and authority.is_file()
            and Path(os.getenv("XAUTHORITY", "")).resolve() == authority
            and os.getenv("HUD_CUA", "") != ""
        )
        return None if admitted else ""
    # Electron sets HUD_WINDWALKER only after its internal-build gate and native consent.
    if "1" not in (os.getenv("HUD_WINDWALKER_DEV"), os.getenv("HUD_WINDWALKER")):
        return ""
    if use_native_screen():
        if sys.platform != "linux" or os.getenv("CUA_DRIVER_RS_ENABLE_WAYLAND") == "1":
            return None
        return "Windwalker cannot capture this Wayland session · use an X11 session"
    if not (
        sys.platform == "linux"
        and os.getenv("DISPLAY", "") != ""
        and os.getenv("XDG_SESSION_TYPE") in (None, "", "x11")
    ):
        return "Windwalker needs an X11 or supported Wayland desktop session"
    missing = [binary for binary in X11_TOOLS if not shutil.which(binary)]
    if missing:
        return f"Windwalker needs {', '.join(missing)} on X11 · install and start again"
    if xwayland_server():
        # X11 input and capture reach only Xwayland apps; native Wayland windows
        # would be invisible to the model and unreachable by its clicks and keys.
        return "Windwalker cannot see Wayland apps on this desktop · use an X11 session"
    return None


def supported_seat():
    return seat_problem() is None


def main() -> int:
    # No capture, driver launch, worker imports or provider calls before admission.
    if sys.argv[1:] == ["--desktop"]:
        problem = seat_problem()
        if problem:
            notify(problem)  # the parent shows this in place of its generic refusal
        if problem is not None:
            return 2
    elif sys.argv[1:] != ["--check"]:
        return 2
    if os.getenv("HUD_WINDWALKER_ENGINE") == "quality-openai":
        from dotenv import dotenv_values
        from hermes_constants import get_hermes_home
        credential = (dotenv_values(get_hermes_home() / ".env", interpolate=False).get("OPENAI_API_KEY") or "").strip()
        if not credential:
            notify("Windwalker quality mode needs OPENAI_API_KEY in the local Hermes .env")
            return 1
    else:
        credential = gemini_key()
    if not credential:
        notify("Windwalker needs GEMINI_API_KEY in the local Hermes .env")
        return 42
    if sys.argv[1:] == ["--check"]:
        return 0
    try:
        from .windwalker import run
    except ImportError as exc:
        notify(missing_component(exc))
        return 1

    return run(start_driver, credential)


if __name__ == "__main__":
    raise SystemExit(main())
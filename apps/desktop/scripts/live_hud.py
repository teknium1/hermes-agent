"""Local Live HUD prototype. Only the dedicated Desktop child runs this module."""

import os
from pathlib import Path
import shutil
import sys

from hermes_cli.nous_account import NousPortalAccountInfo, get_nous_portal_account_info


def eligible(account: NousPortalAccountInfo) -> bool:
    # Account login, JWT claims and prepaid credits alone are not subscriptions.
    access = account.paid_service_access_info
    return (
        account.logged_in
        and account.fresh
        and account.source == "account_api"
        and not account.error
        and not account.is_anonymous_tier
        and (account.portal_base_url or "").rstrip("/")
        == "https://portal.nousresearch.com"
        and account.is_paid
        and access is not None
        and access.has_active_subscription is True
        and access.active_subscription_is_paid is True
    )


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


def start_driver():
    # Only for the private worker with independent effects/focus verification.
    from tools.computer_use.cua_backend import CuaDriverBackend

    environment, motion = driver_settings(
        sys.platform, os.getenv("XDG_SESSION_TYPE", "")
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
        if motion:
            result = driver.call_tool("set_agent_cursor_motion", motion)
            if (
                result.get("structuredContent", {})
                .get("motion", {})
                .get("glide_duration_ms")
                != 1
            ):
                raise RuntimeError("Live cursor timing unavailable")
        if use_native_screen():
            from .windwalker_native import preflight

            result = preflight(driver)
            if not result["supported"]:
                raise RuntimeError(result["reason"])
        return driver
    except BaseException:
        driver.stop()
        raise


def use_native_screen():
    return sys.platform in ("darwin", "win32") or (
        sys.platform == "linux" and os.getenv("WAYLAND_DISPLAY", "") != ""
    )


def supported_seat():
    if not __debug__ or not os.getenv("HUD_OWNER_PID", "").isdigit():
        return False
    if os.getenv("HUD_QA"):
        qa = Path(os.environ["HUD_QA"]).resolve()
        seat = os.getenv("HUD_QA_SEAT", "")
        if not (
            seat.startswith(":") and seat[1:].isdigit() and seat == os.getenv("DISPLAY")
        ):
            return False
        authority = qa.parent / "rig" / "run" / ("xauth-" + seat[1:])
        return (
            sys.platform == "linux"
            and authority.is_file()
            and Path(os.getenv("XAUTHORITY", "")).resolve() == authority
            and os.getenv("HUD_CUA", "") != ""
        )
    # Electron sets HUD_WINDWALKER only after its internal-build gate and native consent.
    if "1" not in (os.getenv("HUD_WINDWALKER_DEV"), os.getenv("HUD_WINDWALKER")):
        return False
    if use_native_screen():
        return (
            sys.platform != "linux" or os.getenv("CUA_DRIVER_RS_ENABLE_WAYLAND") == "1"
        )
    return (
        sys.platform == "linux"
        and os.getenv("DISPLAY", "") != ""
        and os.getenv("XDG_SESSION_TYPE") == "x11"
        and not os.getenv("WAYLAND_DISPLAY")
        and all(
            shutil.which(binary) for binary in ("wmctrl", "xdotool", "xprop", "xrandr")
        )
    )


def main() -> int:
    # No capture, driver launch, worker imports or provider calls before admission.
    if sys.argv[1:] != ["--check"] and (
        sys.argv[1:] != ["--desktop"] or not supported_seat()
    ):
        return 2
    # Fresh /api/oauth/account read; refreshes an expired stored access token first,
    # so a subscriber is not refused just because the last token lapsed.
    account = get_nous_portal_account_info(force_fresh=True)
    if account is None or not eligible(account):
        return 42
    if sys.argv[1:] == ["--check"]:
        return 0
    from .windwalker import run

    return run(start_driver)


if __name__ == "__main__":
    raise SystemExit(main())

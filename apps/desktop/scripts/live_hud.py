"""Local Live HUD prototype. Only the dedicated Desktop child runs this module."""
import os
import sys

from hermes_cli.nous_account import NousPortalAccountInfo, stored_token_account_info


def eligible(account: NousPortalAccountInfo) -> bool:
    # Account login, JWT claims and prepaid credits alone are not subscriptions.
    access = account.paid_service_access_info
    return (
        account.logged_in and account.fresh and account.source == "account_api"
        and not account.error and not account.is_anonymous_tier
        and (account.portal_base_url or "").rstrip("/") == "https://portal.nousresearch.com"
        and account.is_paid and access is not None
        and access.has_active_subscription is True and access.active_subscription_is_paid is True
    )


def driver_settings(platform: str, seat: str) -> tuple[dict[str, str], dict[str, object]]:
    if platform == "linux" and seat == "x11":
        return {"CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS": "0"}, {}
    if platform in {"win32", "darwin"}:
        return {}, {"timing": "fixed", "glide_duration_ms": 1, "dwell_after_click_ms": 0}
    return {}, {}


def start_driver():
    # Only for the private worker with independent effects/focus verification.
    from tools.computer_use.cua_backend import CuaDriverBackend

    environment, motion = driver_settings(sys.platform, os.getenv("XDG_SESSION_TYPE", ""))
    os.environ.update(environment)
    class MacHUDDriver(CuaDriverBackend):
        # Only the HUD verifies the next frame itself. Keep the driver's detached
        # window watch and normal snapshot/target checks. Never retry an input.
        def _action(self, name, args, *, inject_session=True):
            if (name == "click" and "element_index" in args
                    and self._session.supports_input_property(name, "post_action_wait")):
                args = {**args, "post_action_wait": "none"}
            return super()._action(name, args, inject_session=inject_session)

    driver = MacHUDDriver() if sys.platform == "darwin" else CuaDriverBackend()
    driver.start()
    try:
        if motion:
            result = driver.call_tool("set_agent_cursor_motion", motion)
            if result.get("structuredContent", {}).get("motion", {}).get("glide_duration_ms") != 1:
                raise RuntimeError("Live cursor timing unavailable")
        return driver
    except BaseException:
        driver.stop()
        raise


def main() -> int:
    # No capture, driver launch, worker imports or provider calls before admission.
    account = stored_token_account_info()
    if account is None or not eligible(account):
        return 42
    if sys.argv[1:] == ["--check"]:
        return 0
    if sys.argv[1:] != ["--desktop"] or os.environ.get("DISPLAY") != ":187" or not os.getenv("HUD_QA"):
        return 2
    from .windwalker import run
    return run(start_driver)


if __name__ == "__main__":
    raise SystemExit(main())

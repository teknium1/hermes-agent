import unittest
from dataclasses import replace
from hermes_cli.nous_account import NousPaidServiceAccessInfo, NousPortalAccountInfo
from apps.desktop.scripts.live_hud import eligible, driver_settings


class LiveHUD(unittest.TestCase):
    def test_subscription_not_balance(self):
        access = NousPaidServiceAccessInfo(allowed=True, has_active_subscription=True, active_subscription_is_paid=True)
        paid = NousPortalAccountInfo(logged_in=True, source="account_api", fresh=True,
            paid_service_access=True, paid_service_access_info=access, portal_base_url="https://portal.nousresearch.com")
        self.assertTrue(eligible(paid))
        for change in [dict(fresh=False), dict(logged_in=False), dict(source="jwt"), dict(account_tier="anonymous"),
                       dict(paid_service_access=False), dict(paid_service_access_info=None), dict(portal_base_url="https://example.org"),
                       dict(paid_service_access_info=replace(access, has_active_subscription=False, purchased_credits_remaining=100)),
                       dict(paid_service_access_info=replace(access, active_subscription_is_paid=None))]:
            self.assertFalse(eligible(replace(paid, **change)))

    def test_only_measured_paths(self):
        self.assertEqual(driver_settings("linux", "x11"), ({"CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS": "0"}, {}))
        self.assertEqual(driver_settings("win32", ""), ({}, {"timing":"fixed", "glide_duration_ms":1, "dwell_after_click_ms":0}))
        self.assertEqual(driver_settings("darwin", ""), driver_settings("win32", ""))
        for platform, seat in [("linux", "wayland"), ("linux", "")]:
            self.assertEqual(driver_settings(platform, seat), ({}, {}))

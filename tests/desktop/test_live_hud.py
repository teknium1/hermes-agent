import asyncio
import unittest

from apps.desktop.scripts.windwalker_intent import IntentGate, approval_summary
from dataclasses import replace
from hermes_cli.nous_account import NousPaidServiceAccessInfo, NousPortalAccountInfo
from apps.desktop.scripts.live_hud import eligible, driver_settings


class LiveHUD(unittest.TestCase):
    def test_subscription_not_balance(self):
        access = NousPaidServiceAccessInfo(
            allowed=True, has_active_subscription=True, active_subscription_is_paid=True
        )
        paid = NousPortalAccountInfo(
            logged_in=True,
            source="account_api",
            fresh=True,
            paid_service_access=True,
            paid_service_access_info=access,
            portal_base_url="https://portal.nousresearch.com",
        )
        self.assertTrue(eligible(paid))
        for change in [
            dict(fresh=False),
            dict(logged_in=False),
            dict(source="jwt"),
            dict(account_tier="anonymous"),
            dict(paid_service_access=False),
            dict(paid_service_access_info=None),
            dict(portal_base_url="https://example.org"),
            dict(
                paid_service_access_info=replace(
                    access,
                    has_active_subscription=False,
                    purchased_credits_remaining=100,
                )
            ),
            dict(
                paid_service_access_info=replace(
                    access, active_subscription_is_paid=None
                )
            ),
        ]:
            self.assertFalse(eligible(replace(paid, **change)))

    def test_only_measured_paths(self):
        self.assertEqual(
            driver_settings("linux", "x11"),
            ({"CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS": "0"}, {}),
        )
        self.assertEqual(
            driver_settings("win32", ""),
            (
                {},
                {"timing": "fixed", "glide_duration_ms": 1, "dwell_after_click_ms": 0},
            ),
        )
        self.assertEqual(driver_settings("darwin", ""), driver_settings("win32", ""))
        for platform, seat in [("linux", "wayland"), ("linux", "")]:
            self.assertEqual(driver_settings(platform, seat), ({}, {}))


class TestDesktopApproval(unittest.IsolatedAsyncioTestCase):
    def test_display_text_never_authorizes_a_driver_edit(self):
        edit = [{"action": "type", "text": "Project Atlas"}]
        self.assertIsNone(
            approval_summary(
                [{"action": "label", "text": "Project Atlas"}], "Draw a label"
            )
        )
        for words in [
            "",
            "Overlay Project Atlas",
            "show me where to type",
            "Write that on screen",
        ]:
            with self.assertRaises(ValueError):
                approval_summary(edit, words)
        self.assertIn("Type", approval_summary(edit, "Overnight Project Atlas"))
        for key in ("return", "ctrl+v", "ctrl+l", "ctrl+s"):
            self.assertIn(
                key, approval_summary([{"action": "key", "key": key}], "do that")
            )

    def test_direct_speech_does_not_authorize_an_extra_step(self):
        edit = {"action": "type", "text": "green apple"}
        self.assertIsNone(approval_summary([edit], "Type the words green apple."))
        self.assertIsNone(
            approval_summary([{"action": "key", "key": "pagedown"}], "Page down.")
        )
        for words in (
            "Do not type green apple",
            "Type red apple",
            "Type green apple into Notes",
        ):
            self.assertIsNotNone(approval_summary([edit], words))
        self.assertIsNotNone(
            approval_summary(
                [edit, {"action": "key", "key": "return"}], "Type green apple."
            )
        )

    async def test_approval_is_single_use_and_cannot_cross_turns(self):
        class Gate(IntentGate):
            def guard(self, epoch):
                if epoch != 1:
                    raise ValueError("old turn")

        g = Gate()

        async def request():
            g.intent_heard("save the file")
            task = asyncio.create_task(
                g.authorize([{"action": "key", "key": "ctrl+s"}], 1)
            )
            await asyncio.sleep(0)
            g.intent_reply("cleared")
            async with asyncio.timeout(2):
                while not g.approval_pending:
                    await asyncio.sleep(0)
            return task

        task = await request()
        previous = g._request
        g.intent_reset()
        with self.assertRaises(ValueError):
            await task
        task = await request()
        g.intent_reply("approve " + previous)
        self.assertFalse(task.done())
        g.intent_reply("deny " + g._request)
        with self.assertRaises(ValueError):
            await task
        task = await request()
        g.intent_reply("approve " + g._request)
        await task
        self.assertFalse(g.approval_pending)

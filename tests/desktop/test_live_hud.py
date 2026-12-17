import asyncio
import contextlib
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

from apps.desktop.scripts.windwalker_intent import IntentGate, approval_summary
from dataclasses import replace
from hermes_cli.nous_account import NousPaidServiceAccessInfo, NousPortalAccountInfo
from apps.desktop.scripts import live_hud
from apps.desktop.scripts.live_hud import eligible, driver_settings


class LiveHUD(unittest.TestCase):
    def test_subscription_or_portal_approved_credits(self):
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
        credits = replace(
            access,
            has_active_subscription=False,
            active_subscription_is_paid=False,
            reason="usable_credits",
        )
        self.assertTrue(eligible(replace(paid, paid_service_access_info=credits)))
        for change in [
            dict(paid_service_access_info=replace(credits, allowed=False)),
            dict(
                paid_service_access_info=replace(
                    credits, member_spend_cap_exceeded=True
                )
            ),
            dict(paid_service_access=False, paid_service_access_info=credits),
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


class StartFailures(unittest.TestCase):
    """A refused start tells the consented parent why; strangers learn nothing."""

    def test_host_gaps_are_named_only_to_the_consented_parent(self):
        env = {
            "HUD_OWNER_PID": "1",
            "HUD_WINDWALKER": "1",
            "DISPLAY": ":0",
            "XDG_SESSION_TYPE": "x11",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "platform", "linux"),
            patch.object(
                live_hud.shutil,
                "which",
                lambda name: None if name == "xdotool" else "/usr/bin/" + name,
            ),
        ):
            self.assertIn("xdotool", live_hud.seat_problem() or "")
            del os.environ["XDG_SESSION_TYPE"]
            self.assertIn("xdotool", live_hud.seat_problem() or "")
            self.assertFalse(live_hud.supported_seat())
            del os.environ["HUD_WINDWALKER"]
            self.assertEqual(live_hud.seat_problem(), "")

    def test_xwayland_display_is_refused_whatever_the_environment_claims(self):
        # On a Wayland desktop the X11 backend sees and types only into Xwayland
        # apps: native Wayland windows are missing from captures and window lists.
        env = {"HUD_OWNER_PID": "1", "HUD_WINDWALKER": "1", "DISPLAY": ":1024"}
        for claimed in ({"XDG_SESSION_TYPE": "x11"}, {}):
            with (
                patch.dict(os.environ, {**env, **claimed}, clear=True),
                patch.object(sys, "platform", "linux"),
                patch.object(live_hud.shutil, "which", lambda name: "/usr/bin/" + name),
                patch.object(live_hud, "xwayland_server", return_value=True, create=True),
            ):
                self.assertIn("Wayland", live_hud.seat_problem() or "")
        for verdict in (False, None):  # a real X server, or one that cannot be probed
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "platform", "linux"),
                patch.object(live_hud.shutil, "which", lambda name: "/usr/bin/" + name),
                patch.object(live_hud, "xwayland_server", return_value=verdict, create=True),
            ):
                self.assertIsNone(live_hud.seat_problem())

    def test_xwayland_probe_is_unknown_without_a_reachable_display(self):
        with patch.dict(os.environ, {"DISPLAY": ":987654"}, clear=True):
            self.assertIsNone(live_hud.xwayland_server())

    def test_permission_and_dependency_refusals_stay_specific(self):
        missing = ImportError("No module named 'websockets'", name="websockets")
        texts = [
            live_hud.driver_failure(exc)
            for exc in (
                RuntimeError(
                    "macOS Accessibility and Screen Recording grants are required"
                ),
                RuntimeError("cua-driver is not ready: runtime contract is incomplete"),
                missing,
                PermissionError(13, "denied"),
                RuntimeError("0x80070005 at C:\\Users\\someone"),
            )
        ]
        self.assertEqual(len(set(texts)), 5)
        self.assertIn("Screen Recording", texts[0])
        self.assertIn("websockets", texts[2])
        self.assertNotIn("someone", texts[4])  # unknown causes never leak raw text
        out = io.StringIO()
        with (
            patch.dict(sys.modules, {"apps.desktop.scripts.windwalker": None}),
            patch.object(sys, "argv", ["live_hud", "--desktop"]),
            patch.object(live_hud, "seat_problem", return_value=None),
            patch.object(live_hud, "get_nous_portal_account_info"),
            patch.object(live_hud, "eligible", return_value=True),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(live_hud.main(), 1)
        event = json.loads(out.getvalue())
        self.assertEqual(event["kind"], "error")
        self.assertIn("missing a component", event["text"])


    def test_missing_mac_grant_is_named_before_cursor_timing(self):
        # Without the grants the driver also refuses cursor motion; the user must
        # learn which grant is missing, not "Live cursor timing unavailable".
        calls = []

        class FakeDriver:
            def start(self):
                calls.append("start")

            def stop(self):
                calls.append("stop")

            def call_tool(self, name, args):
                calls.append(name)
                return {"structuredContent": {}}

        reason = (
            "Accessibility not granted to CuaDriver: open System Settings > "
            "Privacy & Security, allow it, then restart Live"
        )
        from apps.desktop.scripts import windwalker_native
        from tools.computer_use import cua_backend

        with (
            patch.object(live_hud, "use_native_screen", return_value=True),
            patch.object(live_hud, "driver_settings", return_value=({}, {"duration": 1})),
            patch.object(cua_backend, "CuaDriverBackend", FakeDriver),
            patch.object(
                windwalker_native,
                "preflight",
                return_value={"supported": False, "reason": reason},
            ),
        ):
            with self.assertRaises(RuntimeError) as caught:
                live_hud.start_driver()
        self.assertEqual(str(caught.exception), reason)
        self.assertEqual(calls, ["start", "stop"])
        self.assertIn("Accessibility for CuaDriver", live_hud.driver_failure(caught.exception))
        self.assertNotIn("Screen Recording", live_hud.driver_failure(caught.exception))
        self.assertNotIn("restart Hermes", live_hud.driver_failure(caught.exception))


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

    def test_navigation_mentioning_the_screen_is_routine_but_risk_still_asks(self):
        steps = [
            {"action": "focus", "text": "Chrome"},
            {"action": "key", "key": "ctrl+l"},
            {"action": "type", "text": "discord.com/app"},
            {"action": "key", "key": "return"},
        ]
        words = "Open the Discord server on my screen in Chrome"
        self.assertIsNone(approval_summary(steps, words))
        click = {"action": "click", "x": 400, "y": 700, "target": "Accept invite"}
        self.assertIsNotNone(approval_summary([click], "Open that Discord on my screen"))
        with self.assertRaises(ValueError):
            approval_summary(steps, "Write that on screen")

    def test_approval_follows_consequence_not_gesture(self):
        click = {"action": "click", "x": 400, "y": 700}
        steps = [
            click,
            {"action": "key", "key": "ctrl+v"},
            {"action": "key", "key": "return"},
        ]
        self.assertIsNone(approval_summary(steps, "Paste that into search and run it"))
        from apps.desktop.scripts.windwalker_intent import default_button_risk
        self.assertFalse(default_button_risk("Shortcut to https://example.com/sign-in"))
        self.assertTrue(default_button_risk("Sign in to https://example.com"))
        self.assertIsNone(approval_summary([click], "click there"))
        self.assertIsNone(approval_summary([click], "View the listing. Don't buy anything."))
        self.assertIsNotNone(approval_summary([{**click, "target": "Buy now"}], "View the listing. Don't buy anything."))
        self.assertIn("Destructive change", approval_summary([click], "Delete every file in the Files folder."))
        self.assertIsNone(approval_summary([{**click, "target": "Stop recording"}], "Stop recording."))
        with self.assertRaises(ValueError):
            approval_summary([click], "Stop clicking.")
        for label in (
            "Sign in",
            "Allow microphone access",
            "Place order",
            "Delete forever",
        ):
            self.assertIsNotNone(
                approval_summary([{**click, "target": label}], "click there")
            )
            self.assertIsNotNone(approval_summary(steps, label))
        with self.assertRaises(ValueError):
            approval_summary([click], "Don't click that")

    async def test_permission_button_overrides_bland_speech(self):
        class Gate(IntentGate):
            _confirmed_reason = None

            def guard(self, epoch):
                pass

            def control_context(self, op):
                return ((7, 2), "Browser", self.control)

        gate = Gate()
        gate.control = "Next"
        click = {"action": "click", "x": 400, "y": 700}
        await gate.check_target(click, 1)
        gate.control = "Allow access"
        task = asyncio.create_task(gate.check_target(click, 1))
        async with asyncio.timeout(2):
            while not gate.approval_pending:
                await asyncio.sleep(0)
        gate.control = "Sign in"
        gate.intent_reply("approve " + gate._request)
        with self.assertRaisesRegex(ValueError, "Target changed"):
            await task

    async def test_approval_is_single_use_and_cannot_cross_turns(self):
        class Gate(IntentGate):
            def guard(self, epoch):
                if epoch != 1:
                    raise ValueError("old turn")

        g = Gate()

        async def request():
            g.intent_heard("Sign in to my account")
            task = asyncio.create_task(
                g.authorize([{"action": "key", "key": "return"}], 1)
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

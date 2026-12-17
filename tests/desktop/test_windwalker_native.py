"""Display-free tests for the portable (macOS/Windows) Windwalker backend. TryCUA is faked."""

import asyncio
import base64
import io
import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from apps.desktop.scripts.windwalker_native import (
    NativeScreen,
    preflight,
    translate_key,
)

OWNER = "999"
LOGICAL = (1000, 500)


def png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def win(wid, pid, title, app="App", z=0, off=False):
    return dict(
        window_id=wid, pid=pid, title=title, app_name=app, z_index=z, off_screen=off
    )


def el(index, x, y, w, h, wid=10, pid=100):
    return SimpleNamespace(
        index=index, bounds=(x, y, w, h), window_id=wid, pid=pid, role="AXButton"
    )


class Session:
    def __init__(
        self,
        tools=(
            "get_desktop_state",
            "list_windows",
            "click",
            "get_window_state",
            "bring_to_front",
            "get_screen_size",
        ),
        fg=True,
        discovered=True,
    ):
        self.tools, self.fg, self.capabilities_discovered = set(tools), fg, discovered

    def _has_tool(self, name):
        return name in self.tools

    def supports_input_property(self, tool, prop):
        return self.fg and tool in ("type_text", "press_key", "scroll", "click")


class Fake(NativeScreen):
    def __init__(self, windows, elements=(), scale=2):
        self.wins, self.elements, self.calls = list(windows), list(elements), []
        self.screen = Image.new(
            "RGB", (LOGICAL[0] * scale, LOGICAL[1] * scale), "white"
        )
        self.logical = LOGICAL
        self.runtime = SimpleNamespace(
            log=lambda *a, **k: None,
            emit=lambda *a: self.calls.append(("emit",) + a),
            ops=[
                "label",
                "clear",
                "focus",
                "click",
                "double_click",
                "type",
                "key",
                "scroll",
            ],
            keys=["return", "ctrl+a", "ctrl+y", "ctrl+Page_Down", "backspace"],
        )
        self.b = SimpleNamespace(
            list_windows=lambda: sorted(
                self.wins, key=lambda w: w["z_index"], reverse=True
            ),
            call_tool=lambda name, args, timeout=0: {
                "structuredContent": dict(zip(("width", "height"), self.logical))
            },
            capture=self.capture,
            click=lambda **k: self.ok(
                ("click", k["element"], k["click_count"], k["delivery_mode"])
            ),
            type_text=lambda t, **k: self.ok(("type", t)),
            key=lambda k_, **k: self.ok(("key", k_)),
            scroll=lambda **k: self.ok(("scroll", k["direction"])),
            bring_to_front=self.front,
        )
        self.paused, self.epoch, self.stop = False, 0, asyncio.Event()
        self.recent, self.shots, self.expected, self.acted_at = [], [], "10", 0.0
        self.approval_pending = False

    def focused(self):
        # Hermetic: never read the host's real keyboard focus (lsappinfo on macOS,
        # GetForegroundWindow on Windows); tests that need focus assign their own.
        return None

    def ok(self, call):
        self.calls.append(call)
        return SimpleNamespace(ok=True)

    def front(self, pid, window_id):
        self.calls.append(("front", window_id))
        top = max(w["z_index"] for w in self.wins) + 1
        for w in self.wins:
            if w["window_id"] == window_id:
                w["z_index"] = top
        return SimpleNamespace(ok=True)

    def capture(self, mode, app=None, pid=None, window_id=None):
        self.calls.append(("capture", mode, window_id))
        if mode == "som":
            return SimpleNamespace(png_b64=None, elements=self.elements)
        return SimpleNamespace(png_b64=png(self.screen), elements=[])

    def seed(self):
        data, image, active = self.private_frame()
        self.shots = [(time.monotonic(), image, ())]
        self.recent = [image]
        return data, active


@mock.patch.dict(os.environ, {"HUD_OWNER_PID": OWNER})
class Native(unittest.TestCase):
    def setUp(self):
        self.apps = [win(10, 100, "Notes.txt", z=5), win(20, 200, "Calculator", z=4)]

    def test_current_and_grab(self):
        s = Fake(self.apps)
        data, active = s.seed()
        self.assertEqual(s.current(), (10, 100))
        self.assertEqual(active, "10")
        self.assertEqual(s.size, (2000, 1000))
        self.assertEqual(s.native_size, LOGICAL)
        self.assertEqual(s.last.size, (1600, 800))
        self.assertTrue(base64.b64decode(data).startswith(b"\xff\xd8"))

    def test_protected_front_window_and_unknown_stacking(self):
        for title, app in [
            ("zsh", "iTerm2"),
            ("Windows PowerShell", "powershell"),
            ("x", "1Password"),
        ]:
            s = Fake([win(30, 300, title, app=app, z=9)] + self.apps)
            with self.assertRaisesRegex(ValueError, "Protected"):
                s.current()
        s = Fake([win(30, int(OWNER), "Hermes HUD", z=9)] + self.apps)
        with self.assertRaisesRegex(ValueError, "Protected"):
            s.current()
        s = Fake([win(10, 100, "A", z=0), win(20, 200, "B", z=0)])
        with self.assertRaisesRegex(ValueError, "Frontmost window unknown"):
            s.current()

    def test_puzzle_title_is_not_a_sudo_prompt(self):
        from apps.desktop.scripts.windwalker_screen import SENSITIVE
        title = "Sudoku - Free Online Puzzles - Google Chrome"
        s = Fake([win(10, 100, title, app="chrome.exe", z=5)])
        self.assertIsNotNone(s.private_frame())
        self.assertEqual(s.current(), (10, 100))
        self.assertFalse(SENSITIVE.search(title))
        for prompt in ("sudo apt update", "sudoedit", "gksudo", "sudo.exe"):
            self.assertTrue(SENSITIVE.search(prompt))
            self.assertIsNone(Fake([win(10, 100, prompt, z=5)]).private_frame())

    def test_sensitive_window_holds_frame(self):
        for title, app in [
            ("Unlock Keychain", "SecurityAgent"),
            ("User Account Control", "consent.exe"),
            ("Enter password", "Safari"),
        ]:
            s = Fake(self.apps + [win(40, 400, title, app=app, z=1)])
            self.assertIsNone(s.private_frame())
        hidden = Fake(self.apps + [win(40, 400, "Enter password", z=1, off=True)])
        self.assertIsNotNone(hidden.private_frame())

    def test_display_change_refused(self):
        s = Fake(self.apps)
        s.seed()
        s.logical = (1440, 900)
        with self.assertRaisesRegex(ValueError, "Display changed"):
            s.grab()
        s = Fake(self.apps)
        s.screen = Image.new("RGB", (1000, 1000))
        with self.assertRaisesRegex(ValueError, "Display changed"):
            s.grab()

    def test_focus_unique_unblocked_title(self):
        s = Fake(
            self.apps + [win(30, 300, "Calculator - Terminal", app="Terminal", z=1)]
        )
        s.act({"action": "focus", "text": "calculator"}, 0)
        self.assertIn(("front", 20), s.calls)
        self.assertEqual(s.expected, "20")
        s = Fake(self.apps + [win(21, 201, "Calculator Help", z=1)])
        with self.assertRaisesRegex(ValueError, "Ambiguous window"):
            s.act({"action": "focus", "text": "Calc"}, 0)

    def test_focus_concatenated_title_is_no_window_on_every_platform(self):
        # Two Notepad tabs; the title names only the active one. A request gluing other screen
        # text onto it may mean the other tab: refuse as no match, never pick a window or tab.
        other, active = el(5, 10, 10, 80, 25), el(6, 90, 10, 80, 25)
        other.role, other.label = "TabItem", "Example Domain is used for Illustrative examples"
        active.role, active.label = "TabItem", "Field Notes.txt"
        want = {"action": "focus", "text": "Example Domain is used for Illustra - Field Notes.txt"}
        hidden = win(30, 300, f"{want['text']} - Enter password", "Vault", z=1)
        for platform in ("darwin", "linux", "win32"):
            s = Fake([win(10, 100, "Field Notes.txt - Notepad", "Notepad", 5), hidden], [other, active])
            with mock.patch("sys.platform", platform), self.assertRaisesRegex(ValueError, "^No window$"):
                s.act(want, 0)
            self.assertFalse([c for c in s.calls if c[0] in ("front", "click")], platform)

    def test_spoken_button_after_typing_corrects_near_miss_only_for_unique_explicit_label(self):
        s = Fake(self.apps)
        s.native_size = (3840, 2160)
        s.sent = [{"action": "type"}]
        button = el(1, 1290, 1130, 253, 115)
        button.role, button.label = "Button", "Save draft"
        status = el(2, 1290, 1301, 255, 77)
        status.role, status.label = "Text", "Not saved"
        def point(heard, extra=()):
            s.__dict__["_heard"] = heard
            op = {"action": "click", "x": 364, "y": 608}
            return s.align_named_button(op, [button, status, *extra], *s.native_point(op))
        spoken = "Set the name to Blue Orchard. Click Save Draft and tell me the number."
        self.assertEqual(point(spoken), (1416, 1188))
        self.assertEqual(point(spoken, [button]), (1397, 1313))
        self.assertEqual(point("Don't click Save Draft."), (1397, 1313))
        self.assertEqual(point("Type click Save Draft."), (1397, 1313))
        self.assertEqual(point("Click Save Draft. Wait, cancel that."), (1397, 1313))
        status.role = "Button"
        self.assertEqual(point(spoken), (1397, 1313))

    def test_optional_named_alignment_handles_lists_and_editable_combos(self):
        s = Fake(self.apps)
        s.native_size = LOGICAL
        item = el(1, 50, 110, 100, 30)
        item.role, item.label = "ListItem", "Preferences"
        s.__dict__["_heard"] = "Go to preferences"
        self.assertEqual(s.align_named_button({"target": "Preferences"}, [item], 90, 183), (100, 125))
        item.role, item.label = "Text", "Coastal Trail"
        s.__dict__["_heard"] = "Select Coastal Trail in the results."
        self.assertEqual(s.align_named_button({}, [item], 35, 128), (100, 125))
        item.role, item.label = "ComboBox", "Search the catalog"
        self.assertEqual(s.align_named_button({"target": "Search box"}, [item], 153, 98), (100, 125))
        self.assertEqual(s.align_named_button({"target": "Search box"}, [], 153, 98), (153, 98))

    def test_browser_focus_uses_app_and_tab_targets_do_not_close_tabs(self):
        s = Fake([win(10, 100, "Workspace", "browser.exe", 4), win(11, 101, "Chrome instructions", "Notes", 2)])
        s.act({"action": "focus", "text": "Browser"}, 0)
        self.assertEqual(s.expected, "10")
        s.seed()
        tab = el(2, 400, 5, 120, 30)
        tab.role, tab.label = "TabItem", "Notes - Memory usage: 50 MB"
        close = el(3, 500, 10, 16, 18)
        close.role, close.label = "Button", "Close"
        op = dict(action="click", target="Notes tab", x=508, y=38)
        point = s.align_tab(op, [tab, close], 508, 19)
        self.assertEqual(s.hit([tab, close], *point), tab)
        with self.assertRaisesRegex(ValueError, "Ambiguous target"):
            s.align_tab(dict(op, target="switch tab"), [tab, close], 508, 19)
        self.assertEqual(s.align_tab(dict(op, target="Close tab"), [tab, close], 508, 19), (508, 19))

    def test_app_resolution_uses_catalog_not_title_or_freeform_input(self):
        from apps.desktop.scripts.windwalker_win32 import InstalledApp, resolve_app

        apps = [InstalledApp("North Star", "North_123!App", ""), InstalledApp("Other", "Other", r"C:\Tools\Other.exe")]
        self.assertEqual(resolve_app("north star", apps), apps[0])
        self.assertEqual(resolve_app("Other", apps), apps[1])
        for name in ("north", "north star && input", "https://example.org", "unknown"):
            with self.assertRaises(ValueError):
                resolve_app(name, apps)
        with self.assertRaises(ValueError):
            resolve_app("Other", [*apps, InstalledApp("Other", "Other_1!App", "")])

    def test_new_app_in_background_is_focused_by_identity_once(self):
        from apps.desktop.scripts import windwalker_win32 as api
        from apps.desktop.scripts.windwalker_intent import approval_summary

        s = Fake([win(10, 100, "Notes", "browser", 4)])
        s.focused = lambda: s.visible()[0]
        app = api.InstalledApp("Notes", "Test_1!App", "")
        op = dict(action="open_app", text="Notes")
        with self.assertRaisesRegex(ValueError, "App name required"):
            approval_summary([op], "open the app listed on this page")
        with (
            mock.patch.object(api, "installed_apps", return_value=[app]),
            mock.patch.object(api, "restore_app", return_value=False),
            mock.patch.object(api, "owns_window", side_effect=lambda _, row: row["pid"] == 300),
            mock.patch.object(api, "launch", side_effect=lambda _: s.wins.append(win(22, 300, "Draft", "editor", 1))) as launch,
        ):
            self.assertEqual(s.open_app(op, 0), 22)
            self.assertEqual(s.open_app(op, 0), 22)
            launch.assert_called_once_with(app)

    def test_focus_inactive_tab_requires_unique_exact_identity(self):
        tab = el(8, 10, 10, 80, 25, wid=0, pid=0)
        tab.role, tab.label = "TabItem", "Travel - Memory usage - 24.5 MB"
        s = Fake([win(10, 100, "Work", "App", 1)], [tab])
        click = s.b.click
        s.b.click = lambda **k: (s.wins[0].update(title="Travel - App"), click(**k))[1]  # tab switched
        self.assertEqual(s.focus_tab(s.wins, "travel", 0), 10)
        self.assertIn(("click", 8, 1, "foreground"), s.calls)
        s.elements = [tab, tab]
        with self.assertRaisesRegex(ValueError, "Ambiguous window"):
            s.focus_tab(s.wins, "travel", 0)
        with self.assertRaisesRegex(ValueError, "No window"):
            s.focus_tab(s.wins, "tra", 0)

    def test_click_resolves_one_element(self):
        # Button nested inside its toolbar: the innermost wins. Native point (500,250) for (500,500).
        s = Fake(
            self.apps,
            [
                el(1, 0, 0, 1000, 500),
                el(2, 450, 200, 100, 100),
                el(3, 480, 240, 40, 20),
            ],
        )
        s.seed()
        s.act({"action": "double_click", "x": 500, "y": 500}, 0)
        self.assertIn(("click", 3, 2, "foreground"), s.calls)
        self.assertEqual(s.expected, "10")

    def test_click_refuses_ambiguous_or_missing_target(self):
        cases = {
            "Ambiguous target": [
                el(1, 400, 200, 200, 100),
                el(2, 450, 150, 200, 200),
            ],  # overlapping, not nested
            "No target": [el(1, 0, 0, 10, 10)],
        }
        for msg, elements in cases.items():
            s = Fake(self.apps, elements)
            s.seed()
            with self.assertRaisesRegex(ValueError, msg):
                s.act({"action": "click", "x": 500, "y": 500}, 0)
            self.assertFalse([c for c in s.calls if c[0] == "click"])
        s = Fake(self.apps, [el(1, 450, 200, 100, 100, wid=99, pid=999)])
        s.seed()
        with self.assertRaisesRegex(ValueError, "Protected control"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)

    def test_click_needs_fresh_frame_and_expected_window(self):
        s = Fake(self.apps, [el(1, 450, 200, 100, 100)])
        with self.assertRaisesRegex(ValueError, "No current frame"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)
        s.seed()
        s.expected = "20"
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act({"action": "click", "x": 500, "y": 500}, 0)

    def test_coordinates_are_never_clicked(self):
        s = Fake(self.apps)
        with self.assertRaisesRegex(ValueError, "geometry unavailable"):
            s.target(1, 1)

    def test_key_translation(self):
        self.assertEqual(translate_key("ctrl+a", "darwin"), "cmd+a")
        self.assertEqual(translate_key("ctrl+y", "darwin"), "cmd+shift+z")
        self.assertEqual(translate_key("ctrl+Page_Down", "darwin"), "ctrl+tab")
        self.assertEqual(translate_key("backspace", "darwin"), "delete")
        self.assertEqual(translate_key("ctrl+Page_Down", "win32"), "ctrl+pagedown")
        self.assertEqual(translate_key("ctrl+y", "win32"), "ctrl+y")
        self.assertEqual(translate_key("ctrl+q", "darwin"), "cmd+q")
        with self.assertRaises(ValueError):
            translate_key("cmd+q", "darwin")  # only canonical spellings are delivered

    def test_type_key_scroll_go_to_expected_window(self):
        s = Fake(self.apps)
        s.act({"action": "key", "key": "ctrl+a"}, 0)
        s.act({"action": "type", "text": "hello"}, 0)
        s.act({"action": "scroll", "direction": "down"}, 0)
        self.assertEqual(
            [c for c in s.calls if c[0] in ("key", "type", "scroll")],
            [("key", translate_key("ctrl+a")), ("type", "hello"), ("scroll", "down")],
        )
        with self.assertRaisesRegex(ValueError, "Invalid key"):
            s.act({"action": "key", "key": "ctrl+q $(reboot)"}, 0)
        s.expected = "20"
        with self.assertRaisesRegex(ValueError, "Focus changed"):
            s.act({"action": "type", "text": "x"}, 0)

    def test_return_without_focus_data_surfaces_grant_and_sign_in_buttons(self):
        # Real TryCUA elements carry no focus attribute: Return may fire an unseen default button.
        def button(label, role="AXButton"):
            return SimpleNamespace(
                label=label, role=role, bounds=(0, 0, 10, 10), attributes={}
            )

        s = Fake(self.apps)
        ax = [button("Cancel"), button("Allow"), button("Sign in", role="AXLink")]
        s.b.capture = lambda mode, **k: SimpleNamespace(png_b64=None, elements=ax)
        key = {"action": "key", "key": "return"}
        self.assertEqual(s.control_context(key), ((10, 100), "Notes.txt", "Allow"))
        ax[1] = button("Next")
        self.assertEqual(s.control_context(key), ((10, 100), "Notes.txt", ""))
        # When focus is reported, only the focused control counts.
        ax[:] = [button("Allow"), button("Save")]
        ax[1].attributes = {"focused": True}
        self.assertEqual(s.control_context(key), ((10, 100), "Notes.txt", "Save"))

    def test_hud_on_top_follows_os_focus_and_never_types_into_hud(self):
        # The HUD floats above everything (highest z) but the user is typing in Notes.
        hud = win(30, int(OWNER), "Hermes", app="Hermes", z=99)
        s = Fake([hud] + self.apps)
        s.focused = lambda: {"pid": 100}
        self.assertEqual(s.current(), (10, 100))
        s.act({"action": "type", "text": "hello"}, 0)
        self.assertIn(("type", "hello"), s.calls)
        # HUD itself has keyboard focus: frames still flow, input is refused, nothing typed.
        s = Fake([hud] + self.apps)
        s.focused = lambda: {"pid": int(OWNER)}
        _data, _image, active = s.private_frame()
        self.assertIsNone(active)
        with self.assertRaisesRegex(ValueError, "Hermes has focus"):
            s.act({"action": "type", "text": "x"}, 0)
        # Focus unreadable while Hermes floats on top: fail closed for input only.
        s = Fake([hud] + self.apps)
        s.focused = lambda: None
        self.assertIsNotNone(s.private_frame())
        with self.assertRaisesRegex(ValueError, "Protected"):
            s.act({"action": "key", "key": "return"}, 0)
        self.assertFalse([c for c in s.calls if c[0] in ("type", "key")])

    def test_hermes_identity_not_title_substring(self):
        for title, app in [("hermes.md - Notepad", "Notepad"), ("NousResearch/hermes-agent", "Safari")]:
            s = Fake([win(30, 300, title, app=app, z=9)] + self.apps)
            self.assertEqual(s.current(), (30, 300))
            self.assertIsNotNone(s.private_frame())
        for title, app in [("Hermes — quick check", "Electron"), ("Notes", "Hermes")]:
            s = Fake([win(30, 300, title, app=app, z=9)] + self.apps)
            with self.assertRaisesRegex(ValueError, "Protected"):
                s.current()
            self.assertIsNone(s.private_frame())  # another Hermes instance is never streamed

    def test_embedded_terminal_blocks_typing_not_ordinary_controls(self):
        def ax(label, role, **attrs):
            return SimpleNamespace(label=label, role=role, bounds=(0, 0, 10, 10), attributes=attrs)

        tree = [ax("Cloud Console", "AXLink"), ax("Open Terminal", "AXMenuItem"), ax("Editor", "AXTextArea")]
        s = Fake(self.apps)
        s.b.capture = lambda mode, **k: SimpleNamespace(png_b64=None, elements=tree)
        s.act({"action": "type", "text": "ok"}, 0)
        self.assertIn(("type", "ok"), s.calls)
        tree.append(ax("Terminal 1, zsh", "AXTextArea"))
        with self.assertRaisesRegex(ValueError, "embedded terminal"):
            s.act({"action": "type", "text": "rm"}, 0)
        tree[2].attributes = {"focused": True}  # focus reported on the editor: terminal panel is idle
        s.act({"action": "type", "text": "ok2"}, 0)
        self.assertIn(("type", "ok2"), s.calls)
        self.assertNotIn(("type", "rm"), s.calls)

    def test_hold_names_app_not_title(self):
        s = Fake(self.apps + [win(40, 400, "bank pin 1234 - password", app="1Password", z=1)])
        self.assertIsNone(s.private_frame())
        self.assertEqual(s.hold_name(), "1Password")

    def test_stale_epoch_and_sensitive_block_input(self):
        s = Fake(self.apps)
        s.epoch = 1
        with self.assertRaisesRegex(ValueError, "Stopped"):
            s.act({"action": "type", "text": "x"}, 0)
        s = Fake(self.apps + [win(40, 400, "Enter password", z=1)])
        with self.assertRaisesRegex(ValueError, "Sensitive"):
            s.act({"action": "type", "text": "x"}, 0)

    def test_video_shares_then_holds(self):
        s = Fake(self.apps)
        sent = []

        async def send(**obj):
            sent.append(obj)
            s.stop.set()
            raise asyncio.CancelledError

        s.send, s.frame, s.live, s.lock, s.pause = (
            send,
            0,
            False,
            None,
            lambda state: None,
        )

        async def run():
            s.lock = asyncio.Lock()
            with self.assertRaises(asyncio.CancelledError):
                await s.video()

        asyncio.run(run())
        self.assertEqual(sent[0]["realtimeInput"]["video"]["mimeType"], "image/jpeg")
        self.assertEqual(s.active, "10")


class Preflight(unittest.TestCase):
    def backend(self, **kw):
        return SimpleNamespace(_session=Session(**kw))

    def test_mac_requires_grants(self):
        r = preflight(
            self.backend(),
            "darwin",
            {},
            {"ready": False, "accessibility": True, "screen_recording": False},
        )
        self.assertFalse(r["supported"])
        self.assertIn("Screen Recording", r["reason"])
        r = preflight(
            self.backend(),
            "darwin",
            {},
            {"ready": True, "accessibility": True, "screen_recording": True},
        )
        self.assertTrue(r["supported"], r)
        self.assertFalse(r["capabilities"]["coordinate_click"])
        self.assertTrue(any("rectangles" in g for g in r["gaps"]))

    def test_mac_grant_reason_is_specific_and_ambiguity_fails_closed(self):
        r = preflight(self.backend(), "darwin", {}, {"ready": False, "accessibility": True, "screen_recording": False})
        self.assertIn("Screen Recording not granted", r["reason"])
        self.assertIn("Privacy & Security", r["reason"])
        self.assertNotIn("Accessibility", r["reason"])
        r = preflight(self.backend(), "darwin", {}, {"ready": None, "accessibility": None, "screen_recording": True, "error": "probe timed out"})
        self.assertFalse(r["supported"])
        self.assertIn("Could not confirm the macOS Accessibility grant (probe timed out)", r["reason"])
        r = preflight(self.backend(), "win32", {}, {"ready": None})
        self.assertFalse(r["supported"])
        self.assertIn("could not be confirmed", r["reason"])

    def test_windows_reports_missing_tools(self):
        r = preflight(self.backend(), "win32", {}, {"ready": True})
        self.assertTrue(r["supported"], r)
        r = preflight(
            self.backend(tools=("list_windows",)), "win32", {}, {"ready": True}
        )
        self.assertFalse(r["supported"])
        self.assertIn("full_screen_capture", r["reason"])
        r = preflight(self.backend(fg=False), "win32", {}, {"ready": True})
        self.assertIn("foreground_type", r["reason"])
        r = preflight(self.backend(discovered=False), "win32", {}, {"ready": True})
        self.assertIn("tool list", r["reason"])

    def test_linux(self):
        r = preflight(self.backend(), "linux", {"DISPLAY": ":0"})
        self.assertIn("X11", r["reason"])
        r = preflight(self.backend(), "linux", {"WAYLAND_DISPLAY": "wayland-0"})
        self.assertIn("compositor capture", r["reason"])
        r = preflight(
            self.backend(tools=("list_windows",)),
            "linux",
            {"WAYLAND_DISPLAY": "wayland-0", "CUA_DRIVER_RS_ENABLE_WAYLAND": "1"},
        )
        self.assertIn("compositor capture", r["reason"])
        r = preflight(
            self.backend(),
            "linux",
            {"WAYLAND_DISPLAY": "wayland-0", "CUA_DRIVER_RS_ENABLE_WAYLAND": "1"},
        )
        self.assertTrue(r["supported"], r)
        self.assertFalse(preflight(self.backend(), "freebsd", {})["supported"])

    def test_wayland_without_stacking_or_focus_refuses_before_a_session(self):
        # Measured on headless GNOME Shell 46: TryCUA lists every window with
        # z_index null and Linux has no focus probe, so each step would refuse.
        env = {"WAYLAND_DISPLAY": "wayland-0", "CUA_DRIVER_RS_ENABLE_WAYLAND": "1"}

        def backend(*zs):
            b = self.backend()
            b.list_windows = lambda: [
                {"pid": 10 + i, "window_id": 100 + i, "title": f"w{i}", "z_index": z}
                for i, z in enumerate(zs)
            ]
            return b

        r = preflight(backend(0, 0, 0), "linux", env)
        self.assertFalse(r["supported"])
        self.assertIn("Wayland", r["reason"])
        self.assertIn("front", r["reason"])
        self.assertTrue(preflight(backend(3, 2, 1), "linux", env)["supported"])
        self.assertTrue(preflight(backend(0), "linux", env)["supported"])  # one window: nothing to order


if __name__ == "__main__":
    unittest.main()

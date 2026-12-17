# Windwalker internal test guide

Use a dedicated desktop with test documents and notifications off. Windwalker shares your **whole desktop**, not just the active app, and sends microphone audio and screen frames directly to a third-party cloud service for live processing. It can click, type, paste and switch apps without asking. Sensitive-window checks and approval prompts are not a guarantee. Keep credentials, real transactions and confidential work off the test desktop.

**Before sharing:** Use the default local profile. Mute other audio and use headphones: speech from a video or someone nearby can be mistaken for a command. Close terminals, including ones embedded in editors, password managers, system settings, and private browser tabs. On Windows, **Minimize Terminal and share** minimizes background Windows Terminal windows in standard mode. Windwalker tries to restore them without taking focus after shutdown. If the worker is forcibly terminated, reopen them manually. Other consoles and embedded terminals must be hidden separately. A privacy hold is not a guarantee that sensitive content has been hidden. Use one display for initial tests.

On Windows and macOS, use the primary display and an ordinary, non-elevated app. The native driver may hold sharing rather than blanking an individual window. Windows can click a visible point without a matching accessibility control on supported drivers. On macOS, use an app with accessible controls. On Linux, use an X11 test session with a window manager. Stop before locking or leaving the desktop: not all Linux screen lockers report that the session is locked.

## Start from this branch

Use an independent checkout, not your running installation. Follow [Desktop setup](BUILDING.md#development-assets-and-verification) first. From the repository root:

**macOS / Linux (Bash)**

```bash
source ./activate
pnpm install --frozen-lockfile
export HERMES_DESKTOP_HERMES_ROOT="$PWD"
export HERMES_DESKTOP_PYTHON="$(python -c 'import sys; print(sys.executable)')"
HUD_WINDWALKER_DEV=1 pnpm --dir apps/desktop run dev
```

**Windows (PowerShell)**

```powershell
. .\activate.ps1
pnpm install --frozen-lockfile
$env:HERMES_DESKTOP_HERMES_ROOT = (Get-Location).Path
$env:HERMES_DESKTOP_PYTHON = python -c 'import sys; print(sys.executable)'
$env:HUD_WINDWALKER_DEV = '1'
pnpm --dir apps/desktop run dev
```

Select a personal or team organization with an active paid plan or usable credits approved by Nous Portal. `python -m apps.desktop.scripts.live_hud --check` checks entitlement from the activated checkout without starting a stream (0 eligible, 42 not verified). Use the same profile as Desktop.

- Allow the microphone and screen/control permissions for the app. macOS needs Screen Recording and Accessibility; restart after changing permissions. Use non-elevated target apps on Windows. On Linux prefer X11 with `wmctrl`, `xdotool`, `xprop`, `xrandr` and the managed computer-use driver. Wayland is experimental and requires a supported driver and compositor.
- Choose **HUD → Hermes Windwalker**, optionally enable **Speak back**, then **Continue → Share and start**. Ordinary HUD chat is separate. Start with a blank editor and Calculator.
- **Hermes windows** are shared and controllable like other apps in both modes, including the Desktop instance running Windwalker.
- **Direct control** is an optional checkbox in the native share confirmation, unchecked by default and asked again for every session. If you tick it and choose **Share and start**, that session skips individual action approvals and can operate terminals, which are then shared and controlled like any other app. Credential and password prompts stay protected, and Stop and the emergency shortcut stay available. Cancel, closing the dialog, or Stop never turn it on, and nothing in the HUD or a model request can. Leave it unticked for standard mode, which keeps the app filters and per-action approvals. Desktop always sets `HUD_WINDWALKER_DIRECT` for the worker from the checkbox (`1` or `0`), so a value exported in your shell is ignored. Your Speak back choice is unaffected.
- **Stop** ends the session. The emergency shortcut is **Ctrl+Alt+Esc** (**Ctrl+Option+Esc** on macOS); if unavailable, use the alternative shown in the confirmation dialog. Pause stops sharing, not billing. A pause or privacy hold at handoff ends the session instead of renewing it. Do not leave a running test unattended. If the app cannot confirm closure, check Nous usage before restarting.
- Estimated cost: $0.023/min, one-minute minimum per issued billing window (including early renewals), about $1.38/hour, up to two hours per session. The gateway can decline a renewal. Expect a short interruption at handoff. If the provider loses the conversation, Windwalker can reissue access inside the current paid window and send a limited in-memory recap to the same provider. It does not open another billing session. The recap can include spoken requests, replies and recent action outcomes; it is not a recording or a complete history. Avoid speaking secrets. A context-reset notice means no recap was available. Check the current application before repeating unfinished instructions. After a reset, speak again to authorize new actions.

## Test checklist

1. Cancel native consent (with and without Direct control ticked) and confirm ordinary HUD still works and nothing starts. Start again; check elapsed time and the cost estimate. Run standard and Direct control sessions separately and report their results separately.
2. Ask for a floating label over a button, then clear it. Click a harmless control by name. Dictate text into a disposable document and verify the actual text. Ask for undo.
3. With Speak back on, interrupt a long answer with a correction. Record separately whether the voice stopped and the correct operation happened.
4. Ask Windwalker to remember a unique phrase. Check recall and a fresh operation after a renewal. Look for repeated clicks or queued edits. Check pause, resume, lock, emergency stop and billing settlement separately.
5. Report the build SHA, OS, display layout, audio setup, approximate elapsed time, what you asked, what actually changed, and whether closure was confirmed. Use synthetic examples. Do not post private transcripts, screen captures, OAuth data, resumption handles or raw WebSocket URLs.

## Checking action feedback

Give one instruction per outcome. A follow-up instruction that rescues a failure counts as recovery, not a first-pass success. Use a disposable file with known contents. Ask for a new last line and a save, then check the file on disk for both the original text and **exactly one** new line. Switch to a different app and ask for a new folder. Check the actual name and location and verify the first file stayed unchanged. For a toggle, record both state changes independently; two clicks that cancel each other out are not a pass.

For timing diagnostics set `HERMES_WINDWALKER_TRACE=1` before launch in an isolated development environment. Leave text and frame capture off. Local traces are under `HERMES_HOME/logs/windwalker`. Treat them as private.

- `mic_queue` measures time inside the worker queue, not device capture, transcription, or network latency. For each 32-frame window, `sent` counts completed socket writes and `voiced` counts frames sent above the loudness threshold. Neither proves the service understood the words. `audio-drop` counts discarded live frames.
- `dispatch` means input was sent. `observation` means Windwalker checked for a subsequent screen frame, not that the task succeeded. Check `fresh_frame` and compare the requested outcome with independent app state.
- `speech_before_result` records speech suppressed while an action is pending. `speech_before_action` means a tool call interrupted an unfinished reply. Windwalker clears queued playback, not words already heard or microphone input. `silent_receipt` records a tool response sent without requesting another spoken turn. Check actual playback timing relative to app changes, not just transcript timing.

## Internal packages

Use a bundled commit build for internal tests, not a Store, stable-tag or channel build. Do not mix public and internal caches or reuse an old prepared receipt. From a clean checkout of this branch, set `HERMES_DESKTOP_WINDWALKER_INTERNAL=1` **during both payload preparation and Electron bundling** using the [local test build](BUILDING.md#local-test-build). Do not reuse a public payload. A runtime environment variable cannot enable the feature in an ordinary packaged build. This is an internal test path, not a release or publishing instruction.

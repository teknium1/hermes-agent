# Windwalker internal test guide

### Experimental accuracy runs

`HUD_WINDWALKER_ENGINE=quality-openai` selects a turn-based worker. It waits for silence, sends the utterance to OpenAI transcription, then sends a full-resolution screenshot, the transcript and this task's step history to GPT-6.3 Astra at high reasoning for each decision. It does not generate speech. Requires `OPENAI_API_KEY` in the active local profile; OpenAI bills this separately. No fallback across providers. `quality` instead uses Gemini 4 Hydrogen with audio clips and screenshots (experimental; timed out in Linux QA). Unset uses Gemini Live. In development builds, direct control starts checked in the native sharing dialog; uncheck it for standard mode. Live development sessions use an additional Gemini 4 Hydrogen targeting request for named visual clicks unless `HUD_WINDWALKER_PRECISION=0`.

The quality worker runs one action per decision and checks a fresh frame after input. It is not a verified-success oracle: in particular, closing a context menu does not prove that Copy worked. Check the destination independently in QA. Linux playback tests do not validate Windows popup ownership or DPI.

Use a dedicated desktop with test documents and notifications off. Windwalker shares your **whole desktop**, not just the active app, and sends microphone audio and screen frames directly to Google's Gemini Live API for live processing, using your own Gemini API key. It can click, type, paste and switch apps without asking. Sensitive-window checks and approval prompts are not a guarantee. Keep credentials, real transactions and confidential work off the test desktop.

**Before sharing:** Use the default local profile. Mute other audio and use headphones: speech from a video or someone nearby can be mistaken for a command. Sharing includes everything visible on the captured display. No application is minimized, masked or paused automatically. Hide anything you do not want to share. Use one display for initial tests.

On Windows and macOS, use the primary display and an ordinary, non-elevated app. Windows can click a visible point without a matching accessibility control on supported drivers. On macOS, use an app with accessible controls. On Linux, use an X11 test session with a window manager. Stop before locking or leaving the desktop: not all Linux screen lockers report that the session is locked.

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

Windwalker connects directly to `gemini-live-1`. It needs no Nous account or credits. On Windows the worker also accepts a user-bound `windwalker-gemini.dpapi` file in the local profile when neither dotenv key is set. Put a Google Gemini API key in the Hermes `.env` of the profile Desktop uses (`HERMES_HOME/.env`, e.g. `~/.hermes/.env`):

**Screen grounding.** Video frames are capped at a few hundred tokens each, so Windwalker adds three things. The session requests `MEDIA_RESOLUTION_HIGH` video (`HUD_WINDWALKER_MEDIA`). Each action result attaches one high-resolution copy of the frame at `MEDIA_RESOLUTION_ULTRA_HIGH` (`HUD_WINDWALKER_PART_MEDIA`; empty disables, and a server refusal turns it off for the session). The focused window's accessibility controls, as `id role "label" @x,y`, are kept in context while the session is idle (silent history, resent only when they change) and attached to each action result, so the first click of a request already has exact ids (`HUD_WINDWALKER_CONTROLS=0` disables). Ids stay stable across lists. A click may pass `element` with a listed id: it is re-resolved against the live tree and the control's exact centre is clicked, or nothing is sent if the control is gone. A click whose `target` names exactly one nearby control snaps to it.

```bash
GEMINI_API_KEY=your-key
```

Usage is billed by Google directly to the account behind that key, under your Google terms and rate limits. Hermes does not charge for it, track it or estimate the cost; check usage in your Google account. `python -m apps.desktop.scripts.live_hud --check` checks for the key from the activated checkout without starting a stream (0 key present, 42 `GEMINI_API_KEY` missing). If Desktop shows _Windwalker needs a Google Gemini API key_, the worker exited with 42: add the key to the path shown and start again. Use the same profile as Desktop.

- Allow the microphone and screen/control permissions for the app. macOS needs Screen Recording and Accessibility; restart after changing permissions. Use non-elevated target apps on Windows. On Linux prefer X11 with `wmctrl`, `xdotool`, `xprop`, `xrandr` and the managed computer-use driver. Wayland is experimental and requires a supported driver and compositor.
- Choose **HUD → Hermes Windwalker**, then **Continue → Share and start**. Windwalker is voice in, text out: it never speaks; answers and clarifying questions appear as text in the HUD strip. Ordinary HUD chat is separate. Start with a blank editor and Calculator.
- **Hermes windows** are shared and controllable like other apps in both modes, including the Desktop instance running Windwalker.
- **Direct control** is an optional checkbox in the native share confirmation, unchecked by default and asked again for every session. If you tick it and choose **Share and start**, that session skips individual action approvals and can operate terminals. Credential prompts still restrict input, and Stop and the emergency shortcut stay available. Cancel, closing the dialog, or Stop never turn it on, and nothing in the HUD or a model request can. Leave it unticked for standard mode, which keeps the app filters and per-action approvals. Desktop always sets `HUD_WINDWALKER_DIRECT` for the worker from the checkbox (`1` or `0`), so a value exported in your shell is ignored.
- **Stop** ends the session. The emergency shortcut is **Ctrl+Alt+Esc** (**Ctrl+Option+Esc** on macOS); if unavailable, use the alternative shown in the confirmation dialog. Pause stops sharing your screen and microphone until you resume. Do not leave a running test unattended. Suspend, screen lock and quitting Desktop end the session.
- Sessions run up to two hours, then end on their own; the HUD shows elapsed time against that limit, not a cost. Expect a short interruption when the Live connection is replaced mid-session. If the provider loses the conversation, Windwalker can reconnect and send a limited in-memory recap to the same provider. The recap can include spoken requests, replies and recent action outcomes; it is not a recording or a complete history. Avoid speaking secrets. A context-reset notice means no recap was available. Check the current application before repeating unfinished instructions. After a reset, speak again to authorize new actions.

## Test checklist

1. Cancel native consent (with and without Direct control ticked) and confirm ordinary HUD still works and nothing starts. Remove `GEMINI_API_KEY` and confirm the missing-key error names the `.env` path; restore it. Start again; check elapsed time against the two-hour limit. Run standard and Direct control sessions separately and report their results separately.
2. Ask for a floating label over a button, then clear it. Click a harmless control by name. Dictate text into a disposable document and verify the actual text. Ask for undo.
3. Ask a question about the screen, then interrupt with a correction before the answer appears. Record separately whether a stale answer was shown and whether the correct operation happened. Nothing may ever be heard.
4. Ask Windwalker to remember a unique phrase. Check recall and a fresh operation after a reconnect. Look for repeated clicks or queued edits. Check pause, resume, lock and emergency stop separately, and that the session ends (no further usage on your key).
5. Report the build SHA, OS, display layout, audio setup, approximate elapsed time, what you asked, what actually changed, and whether closure was confirmed. Use synthetic examples. Do not post private transcripts, screen captures, API keys, resumption handles or raw WebSocket URLs.

## Checking action feedback

Give one instruction per outcome. A follow-up instruction that rescues a failure counts as recovery, not a first-pass success. Use a disposable file with known contents. Ask for a new last line and a save, then check the file on disk for both the original text and **exactly one** new line. Switch to a different app and ask for a new folder. Check the actual name and location and verify the first file stayed unchanged. For a toggle, record both state changes independently; two clicks that cancel each other out are not a pass.

For timing diagnostics set `HERMES_WINDWALKER_TRACE=1` before launch in an isolated development environment. Leave text and frame capture off. Local traces are under `HERMES_HOME/logs/windwalker`. Treat them as private.

- `mic_queue` measures time inside the worker queue, not device capture, transcription, or network latency. For each 32-frame window, `sent` counts completed socket writes and `voiced` counts frames sent above the loudness threshold. Neither proves the service understood the words. `audio-drop` counts discarded live frames.
- `dispatch` means input was sent. `observation` means Windwalker checked for a subsequent screen frame, not that the task succeeded. Check `fresh_frame` and compare the requested outcome with independent app state.
- `speech_before_result` records speech suppressed while an action is pending. `speech_before_action` means a tool call interrupted an unfinished reply. Windwalker clears queued playback, not words already heard or microphone input. `silent_receipt` records a tool response sent without requesting another spoken turn. Check actual playback timing relative to app changes, not just transcript timing.

## Internal packages

Use a bundled commit build for internal tests, not a Store, stable-tag or channel build. Do not mix public and internal caches or reuse an old prepared receipt. From a clean checkout of this branch, set `HERMES_DESKTOP_WINDWALKER_INTERNAL=1` **during both payload preparation and Electron bundling** using the [local test build](BUILDING.md#local-test-build). Do not reuse a public payload. A runtime environment variable cannot enable the feature in an ordinary packaged build. This is an internal test path, not a release or publishing instruction.
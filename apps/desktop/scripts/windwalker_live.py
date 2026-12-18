"""Direct Gemini Live 1 streaming with bounded reconnects."""

import asyncio as a
import json
import os
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass

import websockets

LIMIT = 7200
DETACH_SECONDS = 2
ENDPOINT = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


LOCAL_FAILURES = {
    "Microphone stopped": "Microphone stopped · check desktop permissions",
    "Paused at reconnect": "Sharing paused at reconnect · start again to resume",
    "Connection unstable": "Live connection kept dropping · session ended",
    "Quota exceeded": "Google API quota exceeded · check billing for your API key",
}


def failure_message(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if "quota" in getattr(getattr(exc, "rcvd", None), "reason", "").casefold():
        return LOCAL_FAILURES["Quota exceeded"]
    if isinstance(exc, PermissionError):
        return "Google rejected the Gemini API key"
    if type(exc) is RuntimeError and str(exc) in LOCAL_FAILURES:
        # Not a network fault: sending the user to their router hides the cause.
        return LOCAL_FAILURES[str(exc)]
    if isinstance(status, int) and status >= 500:
        return "Live service unavailable · try again later"
    return {
        402: "Check billing on your Google API project",
        403: "Gemini Live access denied · check Google API key restrictions",
        401: "Invalid Gemini API key",
        429: "Live session limit reached · try again later",
    }.get(status, "Live connection ended · check your network and start again")


@dataclass(frozen=True)
class Window:
    number: int
    renew: float
    end: float

    @property
    def rotate(self):
        return max(self.renew + 1, self.end - 12)


def connect(api_key):
    return websockets.connect(
        ENDPOINT, additional_headers={"x-goog-api-key": api_key},
        close_timeout=1, open_timeout=8,
    )


# Session video budget per frame (documented Live knob) and the per-image level for
# screenshots attached to tool results. Google recommends ultra_high for computer use;
# a server that rejects the per-part field turns it off for the rest of the session.
_part_media_refused = False


def part_media():
    level = os.getenv("HUD_WINDWALKER_PART_MEDIA", "MEDIA_RESOLUTION_ULTRA_HIGH")
    return None if _part_media_refused or not level else level


def media_parts(parts):
    level = part_media()
    if not level:
        return parts
    return [{**part, "mediaResolution": {"level": level}} if "inlineData" in part else part for part in parts]


def part_media_refused(exc):
    """A 1007 close naming the per-part field: drop it and reconnect instead of ending the session."""
    global _part_media_refused
    close = exc.rcvd
    if not part_media() or not close or close.code != 1007:
        return False
    if not re.search(r"media.?resolution|unknown name|invalid json payload", close.reason, re.IGNORECASE):
        return False
    _part_media_refused = True
    return True


def google_setup(spec, handle=None):
    return {
        "model": "models/" + spec["model"],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            **({"mediaResolution": video} if (video := os.getenv("HUD_WINDWALKER_MEDIA", "MEDIA_RESOLUTION_HIGH")) else {}),
            "thinkingConfig": {"thinkingLevel": spec.get("thinking_level", "MINIMAL")},
        },
        "systemInstruction": {"parts": [{"text": spec["system_instruction"]}]},
        "inputAudioTranscription": {}, "outputAudioTranscription": {},
        "sessionResumption": {"handle": handle} if handle else {},
        "contextWindowCompression": {"slidingWindow": {}},
        "realtimeInputConfig": {"automaticActivityDetection": {
            "silenceDurationMs": spec["vad"]["silence_duration_ms"],
            "endOfSpeechSensitivity": "END_SENSITIVITY_LOW",
        }},
        "tools": [{"functionDeclarations": spec["tools"]}],
    }


async def setup(ws, spec, handle):
    await ws.send(json.dumps({"setup": google_setup(spec, handle)}))
    if "setupComplete" not in json.loads(await a.wait_for(ws.recv(), 10)):
        raise ValueError("Setup failed")


async def until_rotation(session, window, deadline):
    # Avoid splitting speech and active approvals where possible. The provider
    # may also retire a socket before the end of its paid window.
    target = min(window.rotate, deadline)
    try:
        await a.wait_for(session.go_away.wait(), max(0, target - time.monotonic()))
    except TimeoutError:
        pass
    # Leave time to detach, but let a sentence or desktop operation finish.
    while time.monotonic() < min(window.end - 5, deadline, session.retire_at) and (
        getattr(session, "approval_pending", False)
        or session.inflight
        and not session.inflight.done()
        or time.monotonic() - max(session.last_chunk, session.last_speech) < 2
        or time.monotonic() - session.last_output < 0.5
    ):
        await a.sleep(0.1)


async def pump(session, window, deadline, log):
    receiver = a.create_task(session.receive())
    tasks = [
        a.create_task(fn()) for fn in (session.video, session.audio, session.actions)
    ]
    feed = getattr(session, "controls_feed", None)
    if callable(feed):
        tasks.append(a.create_task(feed()))
    tasks.append(receiver)
    rotate = a.create_task(until_rotation(session, window, deadline))
    try:
        done, _ = await a.wait([*tasks, rotate], return_when=a.FIRST_COMPLETED)
        for task in done:
            task.result()
        if done == {receiver} and session.go_away.is_set():
            return not session.stop.is_set()
        if rotate not in done:
            if not session.stop.is_set():
                raise RuntimeError("Live connection ended")
            return False
        return True
    except websockets.ConnectionClosedOK:
        if not session.go_away.is_set():
            raise
        return not session.stop.is_set()
    except websockets.ConnectionClosedError as exc:
        if exc.rcvd is not None and "quota" in exc.rcvd.reason.casefold():
            raise RuntimeError("Quota exceeded") from exc  # never retried: every reconnect is refused too
        if part_media_refused(exc):
            log("part_media_refused")
            return not session.stop.is_set()
        category = close_category(exc)
        log("socket_lost", code=exc.rcvd.code if exc.rcvd else None, category=category)
        if category == "expired":
            session.resume_handle = None
            return not session.stop.is_set()
        # Google sometimes retires a connection without GoAway. Never retry
        # policy or protocol refusals. The outer loop bounds reconnects.
        if exc.rcvd is not None and exc.rcvd.code not in (1011, 1012, 1013):
            raise
        return not session.stop.is_set()
    finally:
        session.live = False
        session.epoch += 1
        for task in [*tasks, rotate]:
            task.cancel()
        await a.gather(*tasks, rotate, return_exceptions=True)


def retirement(notice):
    now = time.monotonic()
    left = notice.get("timeLeft") if isinstance(notice, dict) else None
    if not isinstance(left, str) or not re.fullmatch(
        r"[0-9]{1,4}(?:\.[0-9]{1,9})?s", left
    ):
        return now
    return now + max(0, float(left[:-1]) - 2)


def expired_resume(exc):
    # During setup or active streaming. Never retry a generic policy refusal.
    close = exc.rcvd
    return bool(
        close
        and close.code == 1008
        and re.fullmatch(
            r"(?:[a-z0-9_./+=-]+ )?session not found or expired[.]?",
            close.reason,
            re.IGNORECASE,
        )
    )


def close_category(exc):
    # No raw provider reasons: they may include session identifiers.
    if expired_resume(exc):
        return "expired"
    if not exc.rcvd or exc.rcvd.code != 1008:
        return "transport"
    reason = exc.rcvd.reason.lower()
    for marker in ("duration", "inactivity", "quota", "policy", "limit", "auth"):
        if marker in reason:
            return marker
    return "other_refusal"


def refresh_due(window, started, deadline):
    # Observed a provider close ~3600s into a resumed conversation. Budget
    # five minutes of margin, not a claim of a documented provider limit.
    return min(deadline, window.end) - started >= 55 * 60


def blocked(session):
    return session.stop.is_set() or session.paused or getattr(session, "held", False)


async def open_stream(stack, session, credential, spec, log):
    for attempt in range(2):
        if blocked(session):
            return None
        ws = await stack.enter_async_context(connect(credential))
        if blocked(session):
            return None
        try:
            await setup(ws, spec, session.resume_handle)
            return ws
        except websockets.ConnectionClosedError as exc:
            if not session.resume_handle or not expired_resume(exc):
                raise
            log(
                "resume_rejected",
                attempt=attempt + 1,
                age=round(time.monotonic() - session.handle_at, 2),
            )
            if not attempt:
                await a.sleep(DETACH_SECONDS)
    return None


def retire(session):
    session.interrupt(rotating=True)
    session.await_speech = True
    session.queue = a.Queue()
    session.shots, session.recent, session.active = [], [], None
    # The replacement stream starts a new turn: keep this one's edits, including
    # unconfirmed ones, so a stale plan cannot retype them.
    session.remember_turn_edits()
    session.sent = []
    session.begin_gap()


def wait_for_readback(session, sc):
    """Do not show a remembered answer to an explicit read-only screen question."""
    if not (sc.get("modelTurn") or sc.get("outputTranscription")):
        return False
    epoch = session.epoch
    if getattr(session, "readback_sent_epoch", None) == epoch or not session.readback_only():
        return False
    # Never resume partway through a sentence that started without evidence.
    session.quiet_epoch = session.readback_wait_epoch = epoch
    return True


def _live_busy(sc):
    # turnComplete can end a spoken segment while reasoning is still running.
    return sc.get("interactionStatus") == "IN_PROGRESS" or sc.get("waitingForInput")


async def prompt_readback(session, sc, emit, log):
    # realtimeInput mid-sentence triggers Live's interrupted event, which
    # correctly invalidates the turn. Wait for the muted reply to finish.
    epoch = session.epoch
    if (not _live_busy(sc) and getattr(session, "readback_wait_epoch", None) == epoch
            and getattr(session, "readback_sent_epoch", None) != epoch
            and session.queue.empty() and session.executing_epoch != epoch
            and session.listening() and not session.await_speech and not sc.get("interrupted")
            and getattr(session, "readback_prompt_epoch", None) != epoch):
        session.readback_prompt_epoch = epoch
        log("readback_wait", frame=session.frame)
        emit("action", "Checking the current screen…")
        await session.send(realtimeInput={"text": (
            'Read-only: call desktop with steps [{"action":"observe"}] now. '
            'Use only the returned image. Say the requested value first. No edits.'
        )})


async def prompt_empty_navigation(session, sc, window):
    """Live sometimes closes an explicit switch silently until the next user question."""
    from .windwalker_intent import incomplete_instruction, readback_only

    text = session.pending_transcript.strip()
    # Only the first completion consumes pending_transcript. Never replay audio,
    # assign a new epoch, manufacture a desktop call or extend the input window.
    if not re.match(r"(?:please )?(?:go|switch|jump) to .+?\btab\b", text, re.IGNORECASE):
        return False
    if (_live_busy(sc) or session.used or session.sent or not session.listening() or session.await_speech
            or not session.recent or session.waiting_for_rest() or sc.get("interrupted")
            or not session.queue.empty() or session.executing_epoch is not None
            or session.last_speech > session.heard_at or session.last_output >= session.heard_at
            or getattr(session, "last_result_at", 0) >= session.heard_at or session.checkpoint.reply
            or not 0 <= time.monotonic() - session.heard_at < window / 2):
        return False
    if incomplete_instruction(text) or readback_only(text) or re.search(
        r"\b(?:stop|cancel|wait|instead|never mind|nevermind|don't|don’t|do not)\b", text, re.IGNORECASE
    ):
        return False
    await session.send(realtimeInput={"text": (
        "No response was received. Respond to the last spoken request only if still current and clear. "
        "Do not repeat any input or treat this reminder as authorization."
    )})
    return True


async def connected(session, ws, window, resumed, emit, log):
    session.ws = ws
    session.go_away.clear()
    session.retire_at = float("inf")
    native = bool(session.resume_handle)
    session.resume_handle = None
    if resumed:
        history = ""
        if not native:
            # Discard now even if this replacement retires before sharing.
            session.end_gap(False)
            history = session.checkpoint.text()
            if history:
                # Seed historical data without requesting a model turn. Only new
                # microphone input can reopen the desktop action gate.
                await session.send(
                    clientContent={
                        "turns": [{"role": "user", "parts": [{"text": history}]}],
                        "turnComplete": False,
                    }
                )
        restored = bool(history)
        session.on_shared = lambda: announce(session, native, restored, emit)
        log("reconnected", segment=window.number, handle=native)
    await a.sleep(0.28)


def announce(session, native, restored, emit):
    kept = session.end_gap(native)
    if not session.listening():
        return
    emit("status", "Listening")
    if not native:
        emit(
            "action",
            "Restored recent context · repeat unfinished instructions"
            if restored
            else "Context reset · repeat your instruction",
        )
    elif not kept:
        emit("action", "Audio interrupted · repeat your instruction")


async def stream(session, credential, spec, deadline, emit, log):
    # Rotate before Google's socket limit. The API key stays in this worker;
    # session handles preserve context but never authorize new desktop input.
    started = time.monotonic()
    drops = 0
    number = 0
    while not session.stop.is_set():
        now = time.monotonic()
        if deadline - now <= 15:
            return
        number += 1
        end = min(deadline, now + 540)
        window = Window(number, end - 30, end)
        async with AsyncExitStack() as stack:
            ws = await open_stream(stack, session, credential, spec, log)
            if blocked(session):
                if not session.stop.is_set():
                    raise RuntimeError("Paused at reconnect")
                return
            if ws is None:
                session.resume_handle = None
            else:
                if not session.resume_handle:
                    started = time.monotonic()
                await connected(session, ws, window, number > 1, emit, log)
                if not await pump(session, window, deadline, log):
                    return
                retire(session)
        if session.stop.is_set() or deadline - time.monotonic() <= 15:
            return
        if session.inflight and not session.inflight.done():
            raise RuntimeError("Action pending at reconnect")
        drops = drops + 1 if time.monotonic() - now < 30 else 0
        if drops > 3:
            raise RuntimeError("Connection unstable")
        emit("status", "Reconnecting…")
        if session.resume_handle and refresh_due(window, started, deadline):
            session.resume_handle = None
        await a.sleep(DETACH_SECONDS)
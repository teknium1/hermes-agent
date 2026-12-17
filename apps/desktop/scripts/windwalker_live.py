"""One consent, one gateway meter, bounded Google Live connections."""

import asyncio as a
import json
import re
import time
import urllib.parse
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime

import websockets

LIMIT = 7200
DETACH_SECONDS = 2
ENDPOINT = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"


LOCAL_FAILURES = {
    "Microphone stopped": "Microphone stopped · check desktop permissions",
    "Connection unstable": "Live connection kept dropping · session ended",
}


def failure_message(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, PermissionError):
        return "Could not verify Nous account access · session ended"
    if type(exc) is RuntimeError and str(exc) in LOCAL_FAILURES:
        # Not a network fault: sending the user to their router hides the cause.
        return LOCAL_FAILURES[str(exc)]
    if isinstance(status, int) and status >= 500:
        return "Live service unavailable · try again later"
    return {
        402: "Not enough Nous credits · check your balance",
        403: "Access declined · check your Nous plan or credits",
        401: "Sign in to Nous again to continue",
        429: "Live session limit reached · try again later",
    }.get(status, "Live connection ended · check your network and start again")


def timestamp(value):
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    raise ValueError("Missing gateway deadline")


@dataclass(frozen=True)
class Window:
    number: int
    renew: float
    end: float

    @property
    def rotate(self):
        return max(self.renew + 1, self.end - 12)

    @classmethod
    def parse(cls, receipt, sid, number):
        offset = time.monotonic() - time.time()
        end = timestamp(receipt.get("expires_at")) + offset
        renew = timestamp(receipt.get("renew_from")) + offset
        if (
            receipt.get("id") != sid
            or type(receipt.get("segment")) is not int
            or receipt["segment"] != number
            or not 0 < end - time.monotonic() <= 1320
            or not end - 1200 <= renew < end
        ):
            raise ValueError("Unexpected gateway window")
        return cls(number, renew, end)


def connect(response):
    if response["ws_url"] != ENDPOINT or not response["token"]:
        raise ValueError("Unexpected Live endpoint")
    return websockets.connect(
        ENDPOINT + "?access_token=" + urllib.parse.quote(response["token"], safe=""),
        close_timeout=1,
        open_timeout=8,
    )


async def setup(ws, handle):
    config = {"model": "models/gemini-4-live"}
    if handle:
        config["sessionResumption"] = {"handle": handle}
    await ws.send(json.dumps({"setup": config}))
    if "setupComplete" not in json.loads(await a.wait_for(ws.recv(), 7)):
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
        category = close_category(exc)
        log("socket_lost", code=exc.rcvd.code if exc.rcvd else None, category=category)
        if category == "expired":
            session.resume_handle = None
            return not session.stop.is_set()
        # Google sometimes retires a connection without GoAway. Never retry
        # policy or protocol refusals. The gateway caps re-mints per segment.
        if exc.rcvd is not None and exc.rcvd.code not in (1011, 1012, 1013):
            raise
        return not session.stop.is_set()
    finally:
        session.live = False
        session.epoch += 1
        for task in [*tasks, rotate]:
            task.cancel()
        await a.gather(*tasks, rotate, return_exceptions=True)


async def renew(session, path, window, api, current=None):
    # Explicit segment numbers make a lost response retry a re-mint, not a
    # second charge. Never create a replacement session behind the user's back.
    if session.stop.is_set() or session.paused or getattr(session, "held", False):
        return None
    if not await a.to_thread(session.check_renewal):
        raise PermissionError("Subscription could not be confirmed")
    number = window.number + int(time.monotonic() >= window.renew)
    # Google allows the same ephemeral credential with a resumption handle
    # during its original lifetime, even with uses=1. A new paid window always
    # requires a gateway renewal. See Live API ephemeral-tokens documentation.
    if blocked(session):
        return None
    if current and session.resume_handle and number == window.number:
        return current, window
    for attempt in range(2):
        if session.stop.is_set() or session.paused or getattr(session, "held", False):
            return None
        try:
            # The gateway's renew schema starts at 2. Segment one uses
            # replayCreate: identical key AND payload, no second hold.
            if number == 1:
                result = await a.to_thread(api, "POST", **session.create_request)
            else:
                result = await a.to_thread(
                    api, "POST", path + "/renew", json={"segment": number}
                )
            break
        except OSError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            if attempt or 400 <= status < 500:
                raise
            await a.sleep(1)
    following = Window.parse(result["session"], path[1:], number)
    if number != window.number and following.end <= window.end + 1:
        raise ValueError("Renewal did not extend the window")
    if number == window.number and abs(following.end - window.end) > 1:
        raise ValueError("Reissue changed the paid window")
    return result, following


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


async def open_stream(stack, session, response, log):
    for attempt in range(2):
        if blocked(session):
            return None
        ws = await stack.enter_async_context(connect(response))
        if blocked(session):
            return None
        try:
            await setup(ws, session.resume_handle)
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


def wait_for_readback(session, sc, speak):
    """Do not play a remembered answer to an explicit read-only screen question."""
    if not speak or not (sc.get("modelTurn") or sc.get("outputTranscription")):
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


def at_limit(window, deadline):
    now = time.monotonic()
    return deadline - now <= 15 or (window.end >= deadline - 2 and now >= window.renew)


async def handoff(session, window, deadline, path, api, response, emit, remints):
    if at_limit(window, deadline) or session.stop.is_set():
        return None
    if session.inflight and not session.inflight.done():
        raise RuntimeError("Action pending at reconnect")
    if remints >= 2 and not session.resume_handle and time.monotonic() < window.renew:
        raise RuntimeError("Connection unstable")
    emit("status", "Reconnecting…")
    if session.resume_handle:
        await a.sleep(DETACH_SECONDS)
    if at_limit(window, deadline):
        return None
    renewed = await renew(session, path, window, api, response)
    if not renewed or blocked(session):
        if not session.stop.is_set():
            emit("error", "Sharing was paused at renewal · session ended")
        return None
    return renewed


async def stream(session, path, response, deadline, api, emit, log):
    window = Window.parse(response["session"], path[1:], 1)
    # One minimum charge per *issued* segment, not once per socket. Derive
    # boundaries from the server instead of assuming ten-minute windows.
    first_start = (
        timestamp(response["session"]["expires_at"])
        - response["session"]["segment_seconds"]
    )
    resumed = False
    started = time.monotonic()
    remints = drops = 0
    while not session.stop.is_set():
        async with AsyncExitStack() as stack:
            ws = await open_stream(stack, session, response, log)
            if blocked(session):
                if not session.stop.is_set():
                    emit("error", "Sharing was paused at renewal · session ended")
                return
            if ws is None:
                # Resume rejected twice: reissue within the authorized window,
                # never open another billing chain or replay old desktop work.
                session.resume_handle = None
            else:
                if not session.resume_handle:
                    started = time.monotonic()
                await connected(session, ws, window, resumed, emit, log)
                if not await pump(session, window, deadline, log):
                    return
                retire(session)
        if drops >= 5 and time.monotonic() < window.renew:
            raise RuntimeError("Connection unstable")
        renewed = await handoff(
            session, window, deadline, path, api, response, emit, remints
        )
        if not renewed:
            return
        replacement, following = renewed
        if following.number == window.number:
            remints += int(replacement is not response)
            drops += 1
        else:
            remints = drops = 0
        response = replacement
        if following.number > window.number:
            # Only on an already-issued renewal, never buy an extra segment.
            if session.resume_handle and refresh_due(following, started, deadline):
                log("context_refresh", age=round(time.monotonic() - started))
                session.resume_handle = None
            receipt = response["session"]
            seconds = receipt["segment_seconds"]
            start = timestamp(receipt["expires_at"]) - seconds
            emit(
                "billing-floor",
                str(min(LIMIT, round(start - first_start) + min(60, seconds))),
            )
        window = following
        resumed = True

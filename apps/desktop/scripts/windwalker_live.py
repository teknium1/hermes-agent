"""One consent, one gateway meter, bounded Google Live connections."""

import asyncio as a
import json
import time
import urllib.parse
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
        return "Could not confirm your paid Nous subscription · session ended"
    if type(exc) is RuntimeError and str(exc) in LOCAL_FAILURES:
        # Not a network fault: sending the user to their router hides the cause.
        return LOCAL_FAILURES[str(exc)]
    if isinstance(status, int) and status >= 500:
        return "Live service unavailable · try again later"
    return {
        402: "Not enough Nous credits · check your balance",
        403: "Access declined · check your paid Nous subscription",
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
    while (
        time.monotonic() < min(window.end - 5, deadline)
        and not session.go_away.is_set()
        and (
            getattr(session, "approval_pending", False)
            or session.inflight
            and not session.inflight.done()
            or time.monotonic() - session.last_chunk < 2
        )
    ):
        await a.sleep(0.1)


async def pump(session, window, deadline):
    tasks = [
        a.create_task(fn())
        for fn in (session.video, session.audio, session.receive, session.actions)
    ]
    rotate = a.create_task(until_rotation(session, window, deadline))
    try:
        done, _ = await a.wait([*tasks, rotate], return_when=a.FIRST_COMPLETED)
        for task in done:
            task.result()
        if rotate not in done:
            if not session.stop.is_set():
                raise RuntimeError("Live connection ended")
            return False
        return True
    except websockets.ConnectionClosedError as exc:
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
    return result, following


async def stream(session, path, response, deadline, api, emit, log):
    window = Window.parse(response["session"], path[1:], 1)
    # One minimum charge per *issued* segment, not once per socket. Derive
    # boundaries from the server instead of assuming ten-minute windows.
    first_start = (
        timestamp(response["session"]["expires_at"])
        - response["session"]["segment_seconds"]
    )
    resumed = False
    remints = 0
    while not session.stop.is_set():
        session.go_away.clear()
        async with connect(response) as ws:
            session.ws = ws
            await setup(ws, session.resume_handle)
            if resumed:
                log(
                    "reconnected",
                    segment=window.number,
                    handle=bool(session.resume_handle),
                )
                if not session.paused:
                    emit("status", "Listening")
                emit(
                    "action",
                    "Reconnected · repeat any unfinished instruction"
                    if session.resume_handle
                    else "Context reset · repeat your instruction",
                )
            session.resume_handle = None
            await a.sleep(0.28)
            if not await pump(session, window, deadline):
                return
            session.interrupt()
            session.await_speech = True
            session.queue = a.Queue()
            session.shots, session.recent, session.active = [], [], None
            session.sent = []
        if (
            session.stop.is_set()
            or deadline - time.monotonic() <= 15
            or window.end >= deadline - 2
            and time.monotonic() >= window.renew
        ):
            return
        if session.inflight and not session.inflight.done():
            raise RuntimeError("Action pending at reconnect")
        if remints >= 2 and time.monotonic() < window.renew:
            raise RuntimeError("Connection unstable")
        emit("status", "Reconnecting…")
        # Give the retired stream time to detach before presenting its handle.
        # Stop and deadman tasks stay active during this interruptible gap.
        if session.resume_handle:
            await a.sleep(DETACH_SECONDS)
        renewed = await renew(session, path, window, api, response)
        if not renewed or session.paused:
            if not session.stop.is_set():
                emit("error", "Sharing was paused at renewal · session ended")
            return
        response, following = renewed
        remints = remints + 1 if following.number == window.number else 0
        if remints > 2:
            raise RuntimeError("Connection unstable")
        if following.number > window.number:
            receipt = response["session"]
            seconds = receipt["segment_seconds"]
            start = timestamp(receipt["expires_at"]) - seconds
            emit(
                "billing-floor",
                str(min(LIMIT, round(start - first_start) + min(60, seconds))),
            )
        window = following
        resumed = True

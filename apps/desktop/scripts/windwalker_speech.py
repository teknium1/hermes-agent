"""Speech-settled gate: when a planned batch may run relative to the user's voice."""

import asyncio as a
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .windwalker_audio import DuplexAudio

from .windwalker_intent import determined_navigation

# Speech-complete gate for the first batch of a turn. Live ends server turns
# at 0.2-0.44 s pauses inside one sentence, so a plan can arrive while the user
# is still talking. Offline replay of e2e3 traces: intra-sentence silences of
# up to 288 ms; finished sentences reached the call with >= 0.78 s of silence
# (or 0.15 s, then none) and 0 voiced frames after it; premature calls were
# followed by 1.4-3.6 s of voiced frames. Hold until SPEECH_QUIET of local
# silence (cap SPEECH_HOLD_CAP); more than SPEECH_CONTINUED voiced frames after
# the call arrived means the plan predates the request.
SPEECH_QUIET = 0.6
SPEECH_HOLD_CAP = 6.0
SPEECH_CONTINUED = 10  # 32 ms frames: ~0.32 s, above a trailing syllable
# Exceptions, measured in tests/desktop/test_windwalker_speech_settled.py:
# - A batch that only moves the view to a target the words already name
#   (determined_navigation) runs at once; the rest of the turn stays gated.
# - Continuation is refused as soon as it is proven, not after the user stops:
#   Live stops transcribing while the call is unresolved.
# Playback alone cannot distinguish echo from a real user correction.
SPEAKING_NOTE = ("The user is still talking. Do not type, click or edit until their full request "
                 "is heard; then continue from it.")


class SpeechSettle:
    """Mixin for windwalker.Session (duplex, chain, epoch, turn_text, last_chunk)."""

    if TYPE_CHECKING:
        duplex: DuplexAudio
        used: bool
        last_chunk: float
        turn_text: str
        paused: bool
        stop: a.Event
        epoch: int

        def waiting_for_rest(self) -> bool: ...
        def speech_log(self, kind, **kw) -> None: ...

    async def speech_settled(self, call, epoch):
        """Hold a first batch until the user's microphone is quiet.

        None: act now (validated afterwards against the latest transcript).
        A finished sentence costs one comparison. A plan the user kept talking
        past is refused silently without consuming the turn, so the complete
        request can still act; nothing queued from that plan may run either.
        """
        duplex = self.duplex
        chain = getattr(self, "chain", None)
        unsettled = None
        if self.used:
            # Follow-ups are gated only in a turn that acted before speech settled.
            unsettled = chain.get("unsettled") if chain and chain.get("epoch") == epoch else None
            if not unsettled:
                return None
            if call.get("_chunk", self.last_chunk) != self.last_chunk:
                return self.unheard_receipt()
        elif self.waiting_for_rest():
            # We asked for the rest; nothing new was heard. Never act on the part.
            self.speech_log("rest_still_missing")
            return {"delivered": 0, "awaiting_speech": True,
                    "error": "Waiting for the rest of the request. Nothing was done.",
                    "hint": "Do not guess the rest or repeat this call."}
        voiced = call.get("_voiced", duplex.voiced)
        chunk = call.get("_chunk", self.last_chunk)
        if unsettled and chunk == unsettled["chunk"]:
            # A later proposal is not evidence that Live heard intervening audio.
            voiced = min(voiced, unsettled["voiced"])
        continued = lambda: duplex.voiced - voiced
        if unsettled and continued() >= SPEECH_CONTINUED:
            return self.unheard_receipt()
        quiet = lambda: time.monotonic() - duplex.last_speech >= SPEECH_QUIET
        if quiet() and continued() < SPEECH_CONTINUED:
            if unsettled and chain is not None:
                chain["unsettled"] = None
            return None
        args = call.get("args")
        steps = args.get("steps") if isinstance(args, dict) else None
        if determined_navigation(steps, self.turn_text):
            # Reversible and already named: move now, keep the rest gated.
            self.speech_log("speech_fast_nav", continued=continued())
            call["_fast"] = unsettled or {"voiced": voiced, "chunk": call.get("_chunk", self.last_chunk)}
            return None
        start = time.monotonic()
        while not quiet() and continued() < SPEECH_CONTINUED and time.monotonic() - start < SPEECH_HOLD_CAP:
            await a.sleep(0.04)
            if self.paused or self.stop.is_set():
                return {"delivered": 0, "error": "Paused. Do not retry."}
            if self.epoch != epoch:
                self.speech_log("stale_call")
                return {"delivered": 0, "error": "Turn changed before this call ran; nothing was done. Do not retry.",
                        "hint": "Wait for the user's next instruction."}
        self.speech_log("speech_hold", held_ms=round(1000 * (time.monotonic() - start)), continued=continued(), settled=quiet())
        if unsettled and chunk != self.last_chunk:
            # A brief correction during the hold invalidates the queued edit.
            return self.unheard_receipt()
        if continued() < SPEECH_CONTINUED and quiet():
            if unsettled and chain is not None:
                chain["unsettled"] = None
            return None
        self.speech_log("plan_before_speech_end")
        return self.unheard_receipt()

    @staticmethod
    def unheard_receipt():
        return {
            "delivered": 0,
            "awaiting_speech": True,
            "error": "The user was still speaking when this was planned. Nothing was done.",
            "hint": "Plan again from the user's complete request. Do not repeat this call.",
        }

    @staticmethod
    def mark_unsettled(call, chain):
        # Acted before speech settled: later batches of this turn must wait
        # for it and for a transcript of anything said since.
        if call.get("_fast"):
            chain["unsettled"] = call["_fast"]

    @staticmethod
    def speaking_result(call, result):
        if call.get("_fast"):
            result.update(user_speaking=True, note=SPEAKING_NOTE)
        return result

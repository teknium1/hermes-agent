"""Separate drawing from physical input. Approvals belong to a single spoken turn."""

import asyncio
import json
import os
import re
import secrets
import time
from typing import TYPE_CHECKING

from .windwalker_feedback import PRE_DISPATCH_REASONS
from .windwalker_tabs import tab_request


# Speech that deliberately asks for the previous request's edit again without
# naming it. Deictic only: "save the file again" repeats saving, not typing.
_REPEAT = re.compile(
    r"^(?:(?:ok(?:ay)?|please|now|and|then|so)\W+)*"
    r"(?:repeat(?: (?:that|it|this|the last(?: one| edit)?))?"
    r"|(?:do|type|write|insert|enter|add|paste) (?:that|it|this|the same(?: text| thing)?)(?: (?:again|once more|here too|too))?"
    r"|(?:same|that|it) (?:again|once more))"
    r"(?:\W+(?:please|here|there|now))*\W*$",
    re.IGNORECASE,
)
# A mention preceded by these does not ask for the text.
_NEGATED = re.compile(r"(?:\b(?:not|never|no|without|except|instead of|rather than|don['’]?t|do not|stop)\b)\W*(?:\w+\W+){0,2}$")
HISTORY_LIMIT = 256
# Punctuation that dictation adds or drops at word edges. Symbols that change
# meaning (+ - . # @ / inside a word) stay significant.
_EDGE = ".,!?;:\"'“”‘’()[]{}…«»„"
_SPACELESS = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\u0e00-\u0e7f]")


def _words(text):
    return " ".join(str(text).casefold().split())


def _literal(text):
    """Dictated form: casefolded words, edge punctuation folded, symbols kept."""
    words = (w.strip(_EDGE) for w in str(text).casefold().split())
    return " ".join(w for w in words if w) or _words(text)


def _tokens(text):
    """Space-delimited literal sequence, so containment respects word edges."""
    return " " + _literal(text) + " "


def _mentioned(text, spoken):
    """True when *spoken* names *text* and does not negate it."""
    if _SPACELESS.search(text):
        # Scripts written without spaces: compare characters, not words.
        return "".join(_literal(text).split()) in "".join(_literal(spoken).split())
    heard, want = _tokens(spoken), _tokens(text)
    at = heard.find(want)
    while at >= 0:
        if not _NEGATED.search(heard[: at + 1]):
            return True
        at = heard.find(want, at + 1)
    return False


# Fields that decide what a step does. Descriptive or unused fields (target,
# a stray x on type) must not make the same edit look new.
_EFFECT_FIELDS = {
    "type": ("text",),
    "key": ("key",),
    "focus": ("text",),
    "open_app": ("text",),
    "label": ("x", "y", "text"),
    "click": ("x", "y"),
    "double_click": ("x", "y"),
    "right_click": ("x", "y"),
    "scroll": ("x", "y", "direction"),
}


def action_identity(op):
    fields = _EFFECT_FIELDS.get(op.get("action"))
    if fields is None:
        return {k: v for k, v in op.items() if k != "target"}
    out = {"action": op.get("action"), **{k: op[k] for k in fields if k in op}}
    if out["action"] == "type" and isinstance(out.get("text"), str):
        # Same words with only edge punctuation or spacing changed: one edit.
        out["text"] = _literal(out["text"])
    return out


# Deterministic fast path: a whole spoken turn that only asks to stop halts
# locally without waiting for a model call. Fillers and "I'm done" may lead;
# a bare "stop" (often "stop that action") or "I'm done" alone does not match.
_SEP = r"[\s,.!?;]+"
_FILLER = r"(?:ok(?:ay)?|alright|all right|right|so|well|please|thanks|thank you|great|perfect|cool|good|yes|yeah)"
_DONE = r"(?:(?:i|we)(?: am|[’']m| are|[’']re) (?:all )?(?:done|finished)(?: here| now)?|that(?: is|[’']s) (?:all|it)|all done)"
_OBJECT = (
    r"(?:wind ?walker|shar(?:e|ing)(?: (?:my |the |this )?screen)?|(?:the |this |my )?(?:screen ?share|session|live session)|"
    r"(?:the |this )?(?:live |wind ?walker )?session)"
)
_STOP_CLAUSE = (
    rf"(?:stop now|shar(?:e in|ing) (?:my |the )?screen"
    rf"|(?:please )?(?:stop|end|quit) {_OBJECT}(?: now| please)?"
    rf"|(?:you can|you may|go ahead and|can you|could you)(?: just)? (?:stop|end|quit|finish)(?: {_OBJECT})?(?:[,.!?;]? (?:now|here|please))*)"
)
_VOICE_STOP = re.compile(
    rf"(?:(?:{_FILLER}|{_DONE}){_SEP})*"
    rf"(?:{_STOP_CLAUSE}|{_DONE}{_SEP}(?:{_FILLER}{_SEP})*(?:please )?(?:stop|quit)(?: now| please)*)"
    rf"(?:{_SEP}{_FILLER})*[.!?]*",
    re.IGNORECASE,
)
_STOP_WORDS = re.compile(
    r"\b(?:stop|end|ending|quit|exit|done|finish(?:ed)?|enough|bye|goodbye|that'?s (?:all|it)|shar(?:e|ing) (?:my |the )?screen)\b",
    re.IGNORECASE,
)
_DICTATION = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|please|now|and)\W+)*(?:type|write|enter|insert|say|spell|paste|dictate)\b",
    re.IGNORECASE,
)


def readback_only(transcript):
    text = transcript.strip()
    if _DICTATION.match(text):
        return False
    return bool(re.search(
        r"\b(?:without (?:editing|changing|modifying|making changes)|"
        r"(?:don['’]t|do not) (?:edit|change|modify|make changes)|read[- ]only)\b",
        text, re.IGNORECASE,
    ) and re.search(r"\b(?:read|tell|describe|what|check|verify|summarize)\b", text, re.IGNORECASE))


def direct_mode():
    """Opt-in for interactive Windwalker testing, never selected by a model call."""
    return os.getenv("HUD_WINDWALKER_DIRECT") == "1"


_DRAW = re.compile(
    r"\b(?:annotat\w*|over[ -]?lays?|floating|labels?|highlight\w*|point out|"
    r"show me where|draw|on (?:my |the )?screen|caption\w*)\b",
    re.IGNORECASE,
)
# A navigation request may mention the screen without asking for an overlay.
_NAVIGATE = re.compile(
    r"^(?:please |can you |could you |now )*(?:open|go to|navigate|browse|switch to|visit|scroll|search)\b",
    re.IGNORECASE,
)
# Confirmation follows the consequence, not the gesture used to trigger it.
_RISKS = (
    (
        "Account sign-in",
        r"sign[ -]?in|log[ -]?in|continue with (?:google|apple|microsoft|github)|connect (?:my |your )?account|oauth",
    ),
    (
        "Grant access",
        r"allow|grant|authori[sz]e|trust this|permissions?|full disk access|share (?:my |your )?(?:screen|location)|make admin|invite (?:a |the )?user",
    ),
    (
        "Payment or transfer",
        r"pay(?:ment| now)?|buy(?: now)?|purchase|place (?:the |my )?order|checkout|transfer (?:funds|money)|wire money|subscribe",
    ),
    (
        "Destructive change",
        r"(?:delete|remove) (?:every|everything|all|(?:these |those |my |the |this |selected )?(?:files?|folders?|directories|items?))|trash (?:all|every|everything|these|those|the|selected)|delete (?:forever|permanently|account|project|repository|workspace|the file|this file)|permanently delete|erase|wipe|empty (?:the )?trash|factory reset|revoke access|discard changes",
    ),
    (
        "External action",
        r"publish|send (?:the |this |an? )?(?:email|message|invite)|share publicly|make public|confirm order|submit (?:the |my )?(?:application|order|payment)|install (?:software|extension|app)",
    ),
)
_PATTERNS = [
    (reason, re.compile(r"\b(?:" + pattern + r")\b", re.IGNORECASE))
    for reason, pattern in _RISKS
]


def risk_reason(text):
    return next((reason for reason, pattern in _PATTERNS if pattern.search(text)), None)


def default_button_risk(label):
    # When the driver cannot identify focus, URLs in unrelated toolbar items
    # are not the default action. Keep visible sign-in and permission labels.
    visible = re.sub(r"https?://\S+", "", label, flags=re.IGNORECASE)
    return control_risk(visible) in ("Account sign-in", "Grant access")


def control_risk(label):
    if label.strip().casefold() in {
        "delete",
        "remove account",
        "move to trash",
        "send",
        "install",
        "confirm purchase",
        "approve",
        "accept invite",
    }:
        return "Consequential action"
    return risk_reason(label)


# Shortcuts whose consequence warrants the same confirmation as a risky click.
# Keys are canonical chords (windwalker.canonical_key): "ctrl" is Cmd on macOS.
_KEY_RISKS = {
    "alt+f4": "Close or quit",
    "ctrl+q": "Close or quit",
    "ctrl+w": "Close or quit",
    "ctrl+shift+q": "Close or quit",
    "ctrl+shift+w": "Close or quit",
    "shift+delete": "Destructive change",
    "ctrl+shift+delete": "Destructive change",
    "ctrl+shift+backspace": "Destructive change",
    "ctrl+alt+shift+backspace": "Destructive change",
    "ctrl+return": "Send or submit",
    "ctrl+shift+return": "Send or submit",
    "alt+s": "Send or submit",
    "ctrl+shift+escape": "System shortcut",
}
# Keys that commit the focused control, so its label is checked before delivery.
COMMIT_KEYS = frozenset({"return", "space", "ctrl+v", "ctrl+return", "shift+return", "alt+return"})


def key_risk(key):
    """Approval reason for a shortcut, or None for ordinary editing/navigation."""
    if not isinstance(key, str):
        return "System shortcut"
    parts = key.split("+")
    if key in _KEY_RISKS:
        return _KEY_RISKS[key]
    if "meta" in parts:
        return "System shortcut"  # Win/Super chords: Run dialog, lock screen, shell
    if "ctrl" in parts and "alt" in parts and parts[-1] in ("delete", "escape", "backspace", "f4"):
        return "System shortcut"
    return None


def operation_summary(step):
    name = step["action"]
    if name == "key":
        return f"Press {step['key']}"
    if name == "type":
        return f"Type {json.dumps(step['text'], ensure_ascii=False)}"
    if name == "open_app":
        return f"Open {json.dumps(step['text'], ensure_ascii=False)}"
    if name == "focus":
        return f"Switch to {json.dumps(step['text'], ensure_ascii=False)}"
    if name == "scroll":
        return f"Scroll {step['direction']}"
    return f"{name.replace('_', ' ').capitalize()} at {step['x'] / 10:g}%, {step['y'] / 10:g}%"


# Speech cut off mid-request ("create a", "rename it to") names no target yet.
_DANGLING = re.compile(
    r"(?:^|\W)(?:a|an|the|to|into|onto|of|for|with|from|named|called|titled|saying|says|and|or|then|my|your)[,:]?$",
    re.IGNORECASE,
)
# A preposition is also a whole word elsewhere (German "an", Polish "to") and
# English strands it after a relative clause ("the file I was working with").
_PREPOSITIONS = frozenset({"an", "to", "into", "onto", "of", "for", "with", "from"})
_ENGLISH = frozenset({
    "a", "the", "it", "this", "that", "and", "my", "your", "me", "please", "in", "on",
    "open", "create", "move", "rename", "switch", "add", "copy", "save", "search", "look", "send",
})
_RELATIVE_CLAUSE = re.compile(r"\w (?<!can )(?<!could )(?<!would )(?<!will )(?<!please )(?:i|we|you|they)\b", re.IGNORECASE)


def incomplete_instruction(transcript):
    text = transcript.strip().rstrip(".!?")
    if re.search(r"\b(?:ctrl|control|command|cmd|alt|shift|letter|press|type)[ +]+a$", text, re.IGNORECASE):
        return False
    words = re.findall(r"\w+", text.casefold())
    if words and words[-1] in _PREPOSITIONS and (
        _ENGLISH.isdisjoint(words[:-1]) or _RELATIVE_CLAUSE.search(text)
    ):
        return False
    return bool(
        re.fullmatch(
            r"(?:please )?(?:select|click|open|type|press|click the|select the)[.!?]*",
            text,
            re.IGNORECASE,
        )
        or _DANGLING.search(text)
    )


# Moves that only change what is in view; the reverse move undoes them.
def determined_navigation(steps, transcript):
    """Only a single, already requested view change can precede settled speech."""
    if not isinstance(steps, list) or len(steps) != 1 or not isinstance(steps[0], dict):
        return False
    op = steps[0]
    text = transcript.strip().casefold()
    if not text or incomplete_instruction(text) or re.search(r"\b(?:no|not|don['’]?t|never|stop|wait|instead|without|unless)\b", text):
        return False
    prefix = r"^(?:(?:please|can you|could you|okay|now)[, ]+)*"
    if op.get("action") == "scroll":
        direction = op.get("direction")
        return direction in ("up", "down") and bool(re.match(prefix + r"scroll\s+" + direction + r"\b", text))
    target = op.get("text")
    if op.get("action") not in ("open_app", "focus") or not isinstance(target, str) or not target.strip():
        return False
    verb = r"(?:open|launch|focus|switch to|go to|in)\s+(?:the\s+)?"
    return bool(re.match(prefix + verb + re.escape(target.strip().casefold()) + r"(?!\w)", text))


def approval_summary(steps, transcript):
    """Fail closed on ambiguous drawing requests. Never infer consent from the screen."""
    if not steps or not transcript.strip():
        raise ValueError("No spoken instruction")
    # A named Stop button is an app action, not permission to continue an old task.
    command = transcript.strip().casefold().removeprefix("please ").rstrip(".!?")
    stop_control = (
        command.startswith("stop ") and len(steps) == 1 and steps[0].get("action") == "click"
        and str(steps[0].get("target", "")).strip().casefold().split(",")[0] == command
    )
    if not stop_control and re.match(
        r"^(?:please )?(?:do not|don't|stop|cancel|never)\b",
        transcript.strip(),
        re.IGNORECASE,
    ):
        raise ValueError("Cancelled instruction")
    actions = {op["action"] for op in steps}
    if incomplete_instruction(transcript):
        raise ValueError("Incomplete spoken instruction")
    # Direct testing skips approval heuristics entirely, not just the dialog.
    if direct_mode() or actions <= {"label", "clear"}:
        return None
    if actions & {"label", "clear"} or (
        _DRAW.search(transcript) and not _NAVIGATE.search(transcript)
    ):
        raise ValueError("Do not edit applications when labeling the screen")
    for op in steps:
        if op["action"] == "open_app" and not re.search(
            r"(?<!\w)" + re.escape(op["text"].strip()) + r"(?!\w)", transcript, re.IGNORECASE
        ):
            raise ValueError("App name required")
    if actions <= {"focus", "scroll"}:
        return None
    # A negative purchase constraint is not a payment request. Actual control
    # labels and proposed actions still undergo the ordinary consequence check.
    spoken = re.sub(r"\b(?:do not|don't|don’t|never) (?:buy|purchase|pay for) anything\b", "", transcript, flags=re.IGNORECASE)
    # Reject the selection itself: a later tool call can replace it with one keystroke.
    whole = re.match(
        r"(?:in [^,;.!?]+?[, ]+)?(?:please )?(?:replace|rewrite) (?:the )?(?:entire|whole) (?:document|file|text)\b"
        r"|select all(?: words)?(?: and .*)?$", command,
    )
    if not whole and any(op["action"] == "key" and op.get("key") == "ctrl+a" for op in steps) and re.search(
        r"\b(?:lines?|paragraphs?|sentences?|words?|characters?|rows?|cells?|selection|title|heading)\b", spoken, re.IGNORECASE
    ):
        raise ValueError("Select all exceeds edit scope")
    reason = risk_reason(spoken)
    for op in steps:
        if op["action"] in ("click", "double_click", "key"):
            reason = reason or control_risk(str(op.get("target", "")))
        if op["action"] == "key":
            reason = reason or key_risk(op.get("key"))
    if not reason:
        return None
    return (
        reason
        + "\n"
        + "\n".join(
            f"{i}. {operation_summary(step)}" for i, step in enumerate(steps, 1)
        )
    )


class IntentGate:
    if TYPE_CHECKING:

        def guard(self, epoch: int) -> None: ...
        def control_context(self, op): ...

    _heard = ""
    _decision = None
    _cleared = None
    _request = None

    @property
    def approval_pending(self):
        return self._decision is not None

    def intent_heard(self, transcript):
        self._heard = transcript.strip()

    def intent_reset(self):
        self._heard = ""
        if self.approval_pending:
            print(json.dumps({"kind": "cancel-approval", "text": ""}), flush=True)
        for future in (self._decision, self._cleared):
            if future is not None and not future.done():
                future.set_result(False)

    def intent_reply(self, line):
        verb, _, nonce = line.strip().partition(" ")
        if verb == "cleared":
            if self._cleared is not None and not self._cleared.done():
                self._cleared.set_result(True)
            return True
        if verb not in ("approve", "deny"):
            return False
        if (
            self._decision is not None
            and not self._decision.done()
            and nonce == self._request
        ):
            self._decision.set_result(verb == "approve")
        return True

    async def check_target(self, op, epoch):
        if direct_mode():
            self.guard(epoch)
            return
        if op["action"] not in (
            "click",
            "double_click",
            "key",
        ):
            return
        if op["action"] == "key" and op["key"] not in COMMIT_KEYS:
            return
        target = await asyncio.to_thread(self.control_context, op)
        self.guard(epoch)
        reason = risk_reason(target[1]) or control_risk(target[2])
        if not reason:
            return
        if reason == self._confirmed_reason:
            self._confirmed_reason = None
            return
        await self.confirm(
            f"{reason}\n{operation_summary(op)}\nControl: {target[2][:100]}", epoch
        )
        if target != await asyncio.to_thread(self.control_context, op):
            raise ValueError("Target changed after approval")
        self.guard(epoch)

    async def authorize(self, steps, epoch):
        self.guard(epoch)
        self._confirmed_reason = None
        summary = approval_summary(steps, self._heard)
        if all(op["action"] in ("label", "clear") for op in steps):
            return
        if self._decision or self._cleared:
            raise ValueError("Another request is pending")
        try:
            self._cleared = asyncio.get_running_loop().create_future()
            print(json.dumps({"kind": "clear", "text": ""}), flush=True)
            if not await asyncio.wait_for(self._cleared, 2):
                raise ValueError("Cancelled")
            self.guard(epoch)
            if summary and not direct_mode():
                await self.confirm(summary, epoch)
                self._confirmed_reason = summary.splitlines()[0]
        except TimeoutError as exc:
            raise ValueError("HUD not ready") from exc
        finally:
            self._request = self._decision = self._cleared = None

    async def confirm(self, summary, epoch):
        self.guard(epoch)
        try:
            self._decision = asyncio.get_running_loop().create_future()
            self._request = secrets.token_hex(16)
            print(
                json.dumps({"kind": "approve", "text": summary, "id": self._request}),
                flush=True,
            )
            if not await asyncio.wait_for(self._decision, 25):
                raise ValueError("Input not approved")
            self.guard(epoch)
        except TimeoutError as exc:
            raise ValueError("Approval expired") from exc
        finally:
            self._request = self._decision = None


# Refusals raised before any step of the batch reached the input thread. The
# model may re-aim once from the latest screen. User-control refusals (stop,
# approval, cancellation, expired speech) are deliberately absent.
CORRECTABLE_REASONS = PRE_DISPATCH_REASONS | frozenset({
    "Target changed", "Target changed; wait for a new instruction", "Focus changed",
    "Focus changed before input", "No current frame", "Frame too old", "Invalid key",
    "Invalid step", "Key not allowed", "Select all exceeds edit scope",
    "Protected window", "Replayed batch",
})


# "Search that elsewhere" / "put it in the search box": an entry verb aimed at
# a reference reuses the previous request's text (only that request's; older
# history still needs the words spoken).
_REUSE = re.compile(
    r"\b(?:search|type|enter|put|paste|write|insert|add|look|find|try|use|move|redo)\b"
    r"(?:\W+\w+){0,3}?\W+(?:it|that|this|them|those|the same(?: thing| text| query)?)\b",
    re.IGNORECASE,
)
# A leading "no," is a correction, not a refusal of the text.
_REUSE_NEGATED = re.compile(r"\b(?:don['’]?t|do not|never|stop|without|not)\W+(?:\w+\W+)?$", re.IGNORECASE)


def resend_sensitive(op):
    """True when sending *op* again repeats its consequence.

    Everything except navigation: text, every key (submit, close chords,
    printable characters, arrows), pointer clicks on controls (toggles, Close
    buttons, menu items), double/right clicks and app launches. Switching to a
    named tab, focusing a window and scrolling only move the view, so a later
    turn may re-aim them without saying "again".
    """
    action = op.get("action")
    if action in ("scroll", "focus", "label", "clear", "observe"):
        return False
    # A model label is not evidence of navigation. Only verified switches
    # bypass the ledger at dispatch; plain coordinate fallbacks remain clicks.
    return True


# Deliberate repetition of the previous input. A question about it ("did it
# close again?") or a negation ("don't do that again") is not a request.
_AGAIN = re.compile(r"\b(?:again|once more|one more time|another time|twice|repeat(?:ed)?|retry|redo)\b", re.IGNORECASE)
_ASKED = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|so|and|but|wait|hm+|um+|uh+|well)\W+)*"
    r"(?:did|does|do you|is|was|were|why|what|how|has|have|are|where|when|who|which)\b",
    re.IGNORECASE,
)
_POLITE = re.compile(r"^\W*(?:(?:ok(?:ay)?|so|and|please|now)\W+)*(?:can|could|would|will) you\b", re.IGNORECASE)
_DENIED = re.compile(r"\b(?:don['’]?t|do not|never|stop|not|no more|without)\b", re.IGNORECASE)


def pointer_retry(text, op):
    """A new imperative can request the same click without using the word 'again'."""
    match = re.fullmatch(
        r"(?:[\W]*(?:dude|please|just|now|okay|ok|well)\b)*\W*"
        r"(?:(right|double)[ -])?click\s+(?:on\s+)?(?:the\s+)?(.+?)[.!\s]*", text, re.IGNORECASE,
    )
    if not match or _DENIED.search(text) or "?" in text:
        return False
    action = ((match[1].lower() + "_") if match[1] else "") + "click"
    requested = _literal(match[2])
    return op.get("action") == action and bool(requested) and (
        requested in ("it", "that", "that spot", "the spot") or requested == _literal(str(op.get("target") or ""))
    )


def repeat_requested(spoken):
    text = " ".join(str(spoken).split())
    if _REPEAT.search(text):
        return True
    again = _AGAIN.search(text)
    if not again or _DENIED.search(text[: again.start()]):
        return False
    if _ASKED.match(text) or (text.rstrip().endswith("?") and not _POLITE.match(text)):
        return False
    return True


def refused_identity(steps):
    """Identity of a batch refused before dispatch. Unlike sent input, the
    named tab counts: the same point under a corrected tab name is new."""
    out = []
    for op in steps:
        ident = action_identity(op)
        tab = op.get("action") in ("click", "double_click") and tab_request(str(op.get("target") or ""))
        out.append({**ident, "tab": list(tab)} if tab else ident)
    return json.dumps(out, sort_keys=True)


# Keys that frame a text entry: focus or select the field before typing
# (address bar, search box, select all) and submit or save after it. Two
# different searches share them, so they repeat only with the text they frame.
# Close, undo, tab and printable keys are not frames.
ENTRY_FRAME_KEYS = frozenset({
    "ctrl+l", "alt+d", "f6", "ctrl+k", "ctrl+e", "ctrl+f", "ctrl+a",
    "return", "ctrl+return", "ctrl+s",
})


def _typed_text(identity):
    if identity.get("action") != "type":
        return None
    t = identity.get("text")
    return t if isinstance(t, str) and t.strip() else None


class EntryClick(dict):
    # Internal dispatch metadata, never accepted from model JSON.
    edit_hit = False


def dispatch_copy(steps, index):
    op = steps[index]
    if op.get("action") == "click":
        for following in steps[index + 1:index + 4]:
            if following.get("action") == "type":
                return EntryClick(op)
            if following.get("action") != "key" or following.get("key") not in {"ctrl+a", "backspace", "delete"}:
                break
    return op.copy()


class SentInput:
    """Input that may have reached the desktop, kept for REPLAY_WINDOW seconds.

    A later turn may not resend a consequential step from this log unless the
    latest speech asks for a repeat; same-turn repeats are judged by the
    follow-up chain instead. A frame key (ENTRY_FRAME_KEYS) is new again when
    the current turn enters text: new text, or the last text named on purpose
    ("search that on the other site"). Which text "that" may name is judged
    by the caller's stale-edit check.
    """

    REPLAY_WINDOW = 10.0

    def __init__(self):
        self.items = []

    def add(self, op, epoch, *, navigation=False):
        if navigation:
            return
        self.items = self.items[-63:] + [(json.dumps(action_identity(op), sort_keys=True), time.monotonic(), epoch)]

    def replays(self, steps, epoch, spoken):
        now = time.monotonic()
        self.items = [e for e in self.items if now - e[1] < self.REPLAY_WINDOW]
        if repeat_requested(spoken):
            return False
        earlier = {fp for fp, _, at_epoch in self.items if at_epoch != epoch}
        text = " ".join(str(spoken).split())
        # A question about the last entry ("did you search that?") asks nothing.
        reuse = refers_to_last(text) and not (
            _ASKED.match(text) or (text.endswith("?") and not _POLITE.match(text))
        )
        batch = [(op, action_identity(op)) for op in steps]
        # A submit/save may consume a preceding entry, never a future one.
        # Conversely, a field-selection shortcut must lead into new text.
        previous = [json.loads(fp) for fp, _, e in self.items if e == epoch]
        def entry(ident):
            return _typed_text(ident) is not None and (reuse or json.dumps(ident, sort_keys=True) not in earlier)

        has_entry = bool(previous and entry(previous[-1]))
        for index, (op, ident) in enumerate(batch):
            prior_entry = has_entry
            has_entry = entry(ident)
            if not resend_sensitive(op) or json.dumps(ident, sort_keys=True) not in earlier:
                continue
            if len(batch) == 1 and pointer_retry(text, op):
                continue
            if reuse and _typed_text(ident) is not None:
                continue
            if ident.get("action") == "key" and ident.get("key") in ENTRY_FRAME_KEYS:
                if ident["key"] in {"return", "ctrl+return", "ctrl+s"}:
                    if prior_entry:
                        continue
                elif index + 1 < len(batch) and entry(batch[index + 1][1]):
                    continue
            return True
        return False


# What may follow the reference when it names the text itself: a text noun
# ("that query") or a place, adverb or connective ("it here", "that again").
# Any other word makes it a determiner for a different object ("that window",
# "this tab"), which says nothing about retyping.
_REUSE_FOLLOW = frozenset({
    "text", "query", "queries", "word", "words", "phrase", "term", "terms", "search", "string",
    "message", "sentence", "line", "entry", "in", "into", "on", "onto", "at", "to", "there", "here",
    "again", "elsewhere", "too", "also", "instead", "now", "please", "then", "and", "for", "from",
    "with", "up", "down", "back", "over", "once", "as", "inside", "under", "below", "above",
})


def refers_to_last(spoken):
    for reuse in _REUSE.finditer(spoken):
        if _REUSE_NEGATED.search(spoken[: reuse.start()]):
            continue
        following = re.match(r"\W*(\w+)", spoken[reuse.end():])
        if following is None or following.group(1).lower() in _REUSE_FOLLOW:
            return True
    return False

"""Separate drawing from physical input. Approvals belong to a single spoken turn."""

import asyncio
import json
import re
import secrets
from typing import TYPE_CHECKING

_DRAW = re.compile(
    r"\b(?:annotat\w*|over[ -]?lays?|floating|labels?|highlight\w*|point out|"
    r"show me where|draw|on (?:my |the )?screen|caption\w*)\b",
    re.IGNORECASE,
)
# Match the actual utterance, never merely the presence of a verb.
_NAVIGATION = {
    "pageup": "page up",
    "pagedown": "page down",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "ctrl+home": "go to the top",
    "ctrl+end": "go to the bottom",
}


def routine_request(step, transcript):
    """Allow a single grounded operation. Never grant an accompanying action."""
    words = re.sub(r"^please\s+", "", transcript.strip(), flags=re.IGNORECASE).removesuffix(".")
    op = step["action"]
    if op == "focus":
        return bool(
            re.fullmatch(
                r"(?:focus|switch to|bring up|show|go to|activate) (?:the )?"
                + re.escape(step["text"]),
                words,
                re.IGNORECASE,
            )
        )
    if op == "scroll":
        return words.casefold() == "scroll " + step["direction"]
    if op == "key":
        return words.casefold() == _NAVIGATION.get(step["key"])
    if op == "type":
        # Literal dictation only. No substitutions, newlines, destination changes or submission.
        match = re.fullmatch(
            r"(?:type|dictate) (?:the words |the word )?(.+)", words, re.IGNORECASE
        )
        return bool(
            match
            and match[1] == step["text"]
            and re.fullmatch(r"[\w ,.'!?-]+", step["text"])
        )
    return False


def operation_summary(step):
    name = step["action"]
    if name == "key":
        return f"Press {step['key']}"
    if name == "type":
        return f"Type {json.dumps(step['text'], ensure_ascii=False)}"
    if name == "focus":
        return f"Switch to {json.dumps(step['text'], ensure_ascii=False)}"
    if name == "scroll":
        return f"Scroll {step['direction']}"
    return f"{name.replace('_', ' ').capitalize()} at {step['x'] / 10:g}%, {step['y'] / 10:g}%"


def approval_summary(steps, transcript):
    """Fail closed on ambiguous drawing requests. Never infer consent from the screen."""
    if not steps or not transcript.strip():
        raise ValueError("No spoken instruction")
    actions = {op["action"] for op in steps}
    if actions <= {"label", "clear"}:
        return None
    if actions & {"label", "clear"} or _DRAW.search(transcript):
        raise ValueError("Do not edit applications when labeling the screen")
    if len(steps) == 1 and routine_request(steps[0], transcript):
        return None
    return "\n".join(
        f"{i}. {operation_summary(step)}" for i, step in enumerate(steps, 1)
    )


class IntentGate:
    if TYPE_CHECKING:

        def guard(self, epoch: int) -> None: ...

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

    async def authorize(self, steps, epoch):
        self.guard(epoch)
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
            if summary:
                self._decision = asyncio.get_running_loop().create_future()
                self._request = secrets.token_hex(16)
                print(
                    json.dumps(
                        {"kind": "approve", "text": summary, "id": self._request}
                    ),
                    flush=True,
                )
                if not await asyncio.wait_for(self._decision, 25):
                    raise ValueError("Input not approved")
                self.guard(epoch)
        except TimeoutError as exc:
            raise ValueError("Approval expired") from exc
        finally:
            self._request = self._decision = self._cleared = None

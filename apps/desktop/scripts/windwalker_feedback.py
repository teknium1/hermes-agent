# Model-facing refusal reasons: fixed strings only, never screen text.
from .windwalker_tabs import TAB_HINTS, TAB_PRE_DISPATCH

REFUSAL_HINTS = {
    **TAB_HINTS,
    "Window unavailable": "The driver lost the window. Previous input may have landed; do not repeat it.",
    "Ambiguous window": "No unique window matched; ask which window.",
    "Invalid title": "Use a short visible window title.",
    "Focus unavailable": "The requested window did not get focus.",
    "No window": "No matching window was visible.",
    "No expected window": "Click the intended app to give it focus.",
    "Focus changed": "Focus changed during the action; check the result.",
    "No target": "No accessible control found at that spot.",
    "Ambiguous target": "Overlapping controls; ask which tab or button.",
    "Frame too old": "The screen preview was stale.",
    "Timed out": "The input may still have reached the app. Inspect the screen before reporting; do not repeat it.",
    "Input unavailable": "Desktop input failed; the cause is unknown.",
    "HUD not ready": "The overlay did not clear in time. No approval was requested.",
    "App unavailable": "The app could not be opened.",
    "App catalog unavailable": "Windows could not list installed apps.",
    "App not found": "No installed app matched that name.",
    "Ambiguous app": "Multiple apps matched; ask for the full name.",
    "App name required": "Ask which app to open.",
    "Document changed before input": "The active document changed. Recheck the intended tab before editing.",
    "Target changed": "The screen changed; wait for the next instruction.",
    "Target changed; wait for a new instruction": "The screen changed; wait for the next instruction.",
    "Focus changed before input": "Another window took focus; ask the user to repeat.",
    "Input not approved": "The action was not approved.",
    "Approval expired": "The approval request timed out.",
    "Protected window": "The active window is not an input target. Focus the requested app first.",
    "No current frame": "No fresh screenshot yet; wait for the next instruction.",
    "Stopped": "This action was interrupted. Do not resume or replay it.",
    "Typing not confirmed": "Text may still be arriving. Do not retype or send further input.",
    "Select all exceeds edit scope": "Select only the requested portion. If you cannot locate it, ask.",
    "Key not allowed": "That shortcut cannot be sent on this system; use another.",
    "Invalid key": "Use a key name like ctrl+s, alt+f4, f5 or left.",
    "Replayed batch": "Repeated input skipped; the outcome is unknown. Check the latest screen before reporting.",
    "Cancelled instruction": "The user cancelled.",
    "Incomplete spoken instruction": "Ask what to open or click.",
    "Do not edit applications when labeling the screen": "Use label only for that request.",
    "Expired or invalid speech turn": "Wait for the user to speak again.",
    "Invalid step": "Send valid steps from the tool schema.",
    "Mixed edits and undo": "Send edits and undo as separate requests.",
}


def refusal_reason(exc):
    if isinstance(exc, ValueError):
        text = str(exc)
        if text in REFUSAL_HINTS:
            return text
        if text.startswith("Protected window"):
            return "Protected window"
    if isinstance(exc, RuntimeError) and str(exc).startswith("cua-driver get_window_state failed: No window with window_id "):
        return "Window unavailable"
    return type(exc).__name__


# Lookup misses that the window code raises before any input. With no
# mark() during the step they prove nothing reached the desktop.
PRE_DISPATCH_REASONS = frozenset({"No window", "Ambiguous window", "Document changed before input"}) | TAB_PRE_DISPATCH


def refusal(reason, delivered=0, attempted=None):
    # Delivered counts steps that finished dispatch; attempted also counts a
    # step whose input may have reached the desktop. Neither is verified.
    attempted = delivered if attempted is None else attempted
    outcome = {"attempted": attempted, "verified": False,
               "outcome": "not_attempted" if not attempted else "partial" if delivered else "uncertain"}
    if not attempted and reason in {"Frame too old", "No current frame"}:
        return {"delivered": 0, "error": reason, "hint": "Check the next screen, then retry once if still needed.", **outcome}
    if attempted > delivered:
        hint = UNCERTAIN_HINT
    else:
        hint = REFUSAL_HINTS.get(reason, "Input failed; tell the user briefly.")
    if delivered:
        head = f"Stopped after {delivered} steps: {reason}. Earlier steps were sent but not verified."
    else:
        head = f"{reason}."
    return {"delivered": delivered, "error": f"{head} Do not retry.", "hint": hint, **outcome}


UNCERTAIN_HINT = "Outcome unknown: this input may have reached the app. Inspect the screen before reporting; do not repeat it."
NO_EFFECT_NOTE = ("Input sent but no visible change: it may not take effect or may be invisible. "
                  "Check the specific result before reporting; correct it only if the screen shows it is still needed.")


def batch_outcome(attempted, fresh, evidence):
    """Attempted input is never success. With a fresh post-input frame the
    model must still verify the specific effect; without one it is unknown."""
    if fresh is None:
        return "unknown"
    if not fresh:
        return "unknown"
    if isinstance(evidence, dict) and not evidence.get("changed_pct") and not evidence.get("regions"):
        targets = evidence.get("targets") or ()
        if all(t.get("near") == "unchanged" for t in targets) and evidence.get("input_effect") in (None, "none"):
            return "no_visible_effect"
    return "unverified"

def add_tab_evidence(receipt, tab_steps, chain, result_note, remaining=0):
    _record_tabs(receipt, tab_steps, chain, result_note)
    if remaining:
        receipt["not_attempted"] = remaining
        receipt["note"] = receipt.get("note", "") + (
            " Remaining steps were not attempted. Inspect the destination before continuing. "
            "For a field use click, not window focus. Do not switch tabs again.")


def _record_tabs(receipt, tab_steps, chain, result_note):
    if tab_steps and chain.get("unobserved"):
        chain["pending_tabs"] = tab_steps
    if tab_steps:
        receipt["verified_tab_steps"] = tab_steps
        if receipt["delivered"] == 1 and receipt.get("fresh_frame"):
            # The OS verified this operation, not the user's broader task.
            receipt.update(verified=True, outcome="tab_selected",
                           note="The requested tab was selected. Do not click it again. "
                                "If switching tabs was the entire request, stop now. "
                                "Only continue with distinct remaining instructions.")
            return
        if receipt["outcome"] == "no_visible_effect":
            receipt["outcome"] = "unverified"
            receipt["note"] = result_note(bool(receipt["followups_left"]), True, receipt["delivered"])
        receipt["note"] = "Named tab selected at listed steps (1-based); no other effect confirmed. " + receipt["note"]

def partial_tab_evidence(receipt, tab_steps, n):
    if tab_steps and n:
        receipt["verified_tab_steps"] = tab_steps
        receipt["error"] = receipt["error"].replace(
            "Earlier steps were sent but not verified.",
            "Listed tab switches verified; other effects unconfirmed.")


def failure_status(reason, delivered):
    """Describe the failure without leaking driver exceptions or claiming the task succeeded."""
    if reason == "Replayed batch":
        return "Repeated input skipped"
    if reason not in REFUSAL_HINTS:
        reason = "Input not confirmed"
    reason = {
        "Ambiguous tab": "Which tab? Say the full title or position",
        "Tab not found": "No matching tab · say its visible title",
        "Tab not confirmed": "Couldn’t verify the switch · check the active tab",
    }.get(reason, reason)
    if not delivered:
        return reason
    count = "1 step" if delivered == 1 else f"{delivered} steps"
    return f"{count} sent · {reason}"
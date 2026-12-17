# Model-facing refusal reasons: fixed strings only, never screen text.
REFUSAL_HINTS = {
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
    "Sensitive window open": "Hide sensitive windows before continuing.",
    "Timed out": "Desktop response timed out; check whether the action landed.",
    "Input unavailable": "Desktop input failed; the cause is unknown.",
    "HUD not ready": "The overlay did not clear in time. No approval was requested.",
    "App unavailable": "The app could not be opened.",
    "App catalog unavailable": "Windows could not list installed apps.",
    "App not found": "No installed app matched that name.",
    "Ambiguous app": "Multiple apps matched; ask for the full name.",
    "App name required": "Ask which app to open.",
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
    "Replayed batch": "Repeated input skipped; the outcome is unknown. Check the latest screen before claiming success.",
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
PRE_DISPATCH_REASONS = frozenset({"No window", "Ambiguous window"})


def refusal(reason, delivered=0):
    if not delivered and reason in {"Frame too old", "No current frame"}:
        return {"delivered": 0, "error": reason, "hint": "Check the next screen, then retry once if still needed."}
    hint = REFUSAL_HINTS.get(reason, "Input failed; tell the user briefly.")
    head = f"Stopped after {delivered} steps: {reason}." if delivered else f"{reason}."
    return {"delivered": delivered, "error": f"{head} Do not retry.", "hint": hint}


def failure_status(reason, delivered):
    """Describe the failure without leaking driver exceptions or claiming the task succeeded."""
    if reason == "Replayed batch":
        return "Repeated input skipped"
    if reason not in REFUSAL_HINTS:
        reason = "Input not confirmed"
    if not delivered:
        return reason
    count = "1 step" if delivered == 1 else f"{delivered} steps"
    return f"{count} sent · {reason}"

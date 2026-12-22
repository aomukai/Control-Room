"""Agent-facing checkpoint protocol. Parsing never grants continuation rights."""

import re

MARKER = "[MYCELIUM_CHECKPOINT]"
MAX_CHECKPOINT_BYTES = 36 * 1024
# Context usage at or above this tier is the safety threshold: the turn hands
# over now, without waiting for anything still in flight.
SAFETY_TIER = 3
REQUEST = ("Control Room requests a handover now. Do not start more ordinary work. "
           "Settle outstanding operations; then call the ripcord skill as your only action. "
           "Use the ripcord tool or python3 \"$CONTROL_ROOM_HELPERS\"/ripcord.py with structured working state, not a summary. "
           "Any last words? If you need user decisions, even if already asked, include the actual questions "
           "in ask_user (--ask-user) to pause. Otherwise use continuation=resume (--continuation resume). "
           "A prose response does not trigger rollover. Never include secrets.")
SAFETY_REQUEST = ("Control Room requests a handover now. Stop immediately: do not wait for running tests, "
                  "tools or builds. Call the ripcord skill as your only action, now. "
                  "Anything still in flight is aborted and recorded in the checkpoint, and can be restarted "
                  "after the handover. "
                  "Use the ripcord tool or python3 \"$CONTROL_ROOM_HELPERS\"/ripcord.py with structured working state, not a summary. "
                  "If you need user decisions, even if already asked, include the actual questions "
                  "in ask_user (--ask-user) to pause. Otherwise use continuation=resume (--continuation resume). "
                  "A prose response does not trigger rollover. Never include secrets.")
_MARKER_LINE = re.compile(r"^" + re.escape(MARKER) + r"[ \t]*\r?$", re.MULTILINE)


def checkpoint(text: str) -> str | None:
    """Extract the last standalone marker's payload, never an earlier fallback."""
    if not isinstance(text, str):
        return None
    last = None
    for match in _MARKER_LINE.finditer(text):
        last = match
    if last is None or len(text) - last.end() > MAX_CHECKPOINT_BYTES + 2:
        return None
    body = text[last.end():].strip("\r\n")
    if not body.startswith("Objective:") or "\0" in body or body.rstrip().endswith(("```", "~~~")):
        return None
    try:
        if len(body.encode("utf-8")) > MAX_CHECKPOINT_BYTES:
            return None
    except UnicodeEncodeError:
        return None
    for label in ("Objective", "Verified", "Next"):
        if not re.search(rf"^{label}:[ \t]*\S", body, re.MULTILINE):
            return None
    return body.rstrip()


def tier(used, size):
    if type(used) is not int or type(size) is not int or size <= 0 or used < 0:
        return 0
    return min(3, 4 * used // size)


def instruction(level, used, size):
    choice = {
        1: "Checkpoint now if useful, continue to 50%, or finish normally without rollover.",
        2: "Checkpoint now if useful, continue to 75%, or finish normally without rollover.",
        3: "Safety threshold reached. No more ordinary actions.",
    }[level]
    prefix = f"Context {used}/{size}. Safety buffer starts at {3*size//4}. {choice} "
    return prefix + (SAFETY_REQUEST if level == 3 else
                     "Estimate remaining work. Optional snapshots: context_status, time_left or python3 \"$CONTROL_ROOM_HELPERS\"/ripcord.py --context-status/--time-left. "
                     "At a natural cutoff use the ripcord skill, not a prose checkpoint.")

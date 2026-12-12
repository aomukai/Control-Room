"""Agent-facing checkpoint protocol. Parsing never grants continuation rights."""

import re

MARKER = "[MYCELIUM_CHECKPOINT]"
MAX_CHECKPOINT_BYTES = 8192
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
        3: "Safety threshold reached. Finish normally now if done; otherwise checkpoint now. No more actions.",
    }[level]
    return (f"Context {used}/{size} tokens. Decision tiers: {size//4}, {size//2}, {3*size//4}. "
            "Estimate whether the remaining task fits before the safety buffer. Choose a natural cutoff "
            "now or at a later tier, or finish without rollover if it fits. Do not narrate the decision. "
            f"{choice} The 75% safety threshold always applies. "
            f"To checkpoint, take no more actions or tool calls. Start your final message with {MARKER} "
            f"alone on its own line, then working state, not a summary (max {MAX_CHECKPOINT_BYTES} UTF-8 bytes). "
            "Use these literal labels in order, each with a value on its line: Objective: goal and constraints; "
            "Verified: evidence, files, tests and gaps; Next: exact next step and blockers.")

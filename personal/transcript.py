"""Typed, deduplicated transcript records for memory capture.

Transport transcripts contain more than the model's actual experience: system
prompts, injected reminders and repeated rows. Memory capture should receive
only deduplicated conversational records, never system scaffolding.
"""

from dataclasses import dataclass
import hashlib
import re


SYSTEM_ROLES = frozenset({"system", "developer"})
REMINDER = re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.IGNORECASE | re.DOTALL)
LABELS = {"assistant": "Assistant", "user": "User", "toolResult": "Tool result"}


@dataclass(frozen=True)
class TranscriptRecord:
    kind: str
    role: str
    text: str
    key: str


def strip_system_blocks(text):
    if not isinstance(text, str):
        return ""
    cleaned = REMINDER.sub("", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _record_key(row, message, role, text):
    for value in (row.get("id"), message.get("id"), message.get("toolCallId")):
        if isinstance(value, str) and value:
            return f"id:{value}"
    digest = hashlib.sha256(f"{role}\0{text}".encode("utf-8", "replace")).hexdigest()
    return f"text:{digest}"


def transcript_records(rows):
    """Return (session_id, records) from decoded OMP session rows.

    System/developer messages are dropped, system-reminder blocks are stripped
    from text parts, and duplicate rows (same record id, or same role+text when
    no id is present) are emitted once. Order is preserved.
    """
    session_id = None
    records, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("type") == "session" and isinstance(row.get("id"), str) and session_id is None:
            session_id = row["id"]
        if row.get("type") != "message":
            continue
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if not isinstance(role, str) or role.lower() in SYSTEM_ROLES:
            continue
        content = message.get("content")
        pieces = []
        if isinstance(content, str):
            pieces.append(strip_system_blocks(content))
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    cleaned = strip_system_blocks(part["text"])
                    if cleaned:
                        pieces.append(cleaned)
                elif part.get("type") == "toolCall":
                    pieces.append(f"[tool call] {part.get('name') or 'tool'}")
        text = strip_system_blocks(" ".join(piece for piece in pieces if piece))
        if not text:
            continue
        key = _record_key(row, message, role, text)
        if key in seen:
            continue
        seen.add(key)
        records.append(TranscriptRecord(
            kind="tool_result" if role == "toolResult" else "message",
            role=role, text=text, key=key,
        ))
    return session_id, records


def render_records(records, limit=20000, tool_limit=200, message_limit=600):
    lines = []
    for record in records:
        label = LABELS.get(record.role, record.role or "Message")
        text = record.text
        cap = tool_limit if record.role == "toolResult" else message_limit
        if len(text) > cap:
            text = text[:cap] + " …"
        lines.append(f"{label}: {text}")
    return "\n".join(lines)[:limit]

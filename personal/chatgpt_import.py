"""Import the visible text of one explicitly selected ChatGPT export conversation."""

from datetime import datetime, timezone
import re
from uuid import uuid4

from conversations import ID, now
from memories import InputError, clean_text


ROUTE = re.compile(rf"/api/mycelia/({ID})/chatgpt-import")
METADATA = """CREATE TABLE IF NOT EXISTS chatgpt_imports(
    external_id TEXT PRIMARY KEY, chat TEXT NOT NULL UNIQUE REFERENCES chats(id)
)"""


def import_conversation(service, scope, data):
    external_id = clean_text(data["externalId"], label="Source conversation ID", max_bytes=256)
    title = clean_text(data["title"], label="Conversation title", max_bytes=200)
    messages = data["messages"]
    if not isinstance(messages, list) or not 1 <= len(messages) <= 10000:
        raise InputError("Choose a conversation with 1 to 10,000 visible text messages.")
    rows = []
    for message in messages:
        if not isinstance(message, dict) or set(message) != {"role", "text", "time"}:
            raise InputError("Invalid exported message.")
        role = message["role"]
        if role not in ("user", "assistant"):
            raise InputError("Only user and assistant messages can be imported.")
        body = clean_text(message["text"], label="Exported message", max_bytes=2 * 1024 * 1024, strip=False)
        at = message["time"]
        if at is not None:
            try:
                if type(at) not in (int, float):
                    raise ValueError
                at = datetime.fromtimestamp(at, timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                raise InputError("Invalid exported message time.") from None
        rows.append((body, None, at) if role == "user" else ("", body, at))

    with service.library.identity_guard(scope) as identity, service.db(scope) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(METADATA)
        existing = db.execute("SELECT chat FROM chatgpt_imports WHERE external_id=?", (external_id,)).fetchone()
        if existing:
            chat = existing["chat"]
            previous = db.execute("SELECT question,answer FROM turns WHERE chat=? ORDER BY rowid", (chat,)).fetchall()
            if len(previous) > len(rows) or any(tuple(old) != new[:2] for old, new in zip(previous, rows)):
                raise InputError("This export uses a different conversation branch. The saved transcript has been preserved.")
            start = len(previous)
        else:
            chat, start = uuid4().hex, 0
            db.execute("INSERT INTO chats VALUES (?,?,?)", (chat, title, rows[0][2] or now()))
            db.execute("INSERT INTO chat_kinds VALUES (?,'chatgpt-import')", (chat,))
            db.execute("INSERT INTO chatgpt_imports VALUES (?,?)", (external_id, chat))
        if rows[start:]:
            service.bind_identity(db, chat, identity)
        for question, answer, at in rows[start:]:
            key = uuid4().hex
            ingested = now()
            db.execute("""INSERT INTO turns(id,chat,created,question,answer,core,state,capture)
                          VALUES(?,?,?,?,?,'ChatGPT','complete',1)""", (key, chat, at or ingested, question, answer))
            service.record_provenance(db, scope, chat, key, "chatgpt-import", identity,
                                      sessionId=chat, messageAt=at, ingestedAt=ingested)
            service.queue(db, chat, key, question, answer)
    service.wake.set()
    return {"id": chat, "added": len(rows) - start}


def route(handler, target):
    match = ROUTE.fullmatch(target.path)
    if not match:
        return False
    if handler.command != "POST":
        raise KeyError(target.path)
    data = handler.body(("externalId", "title", "messages"))
    handler.json(200, import_conversation(handler.server.conversations, match[1], data))
    return True

"""Plain OpenAI-compatible chat bound to a core card (endpoint + model).

The IDE/agent "native" chat cannot serve a card that only names an
OpenAI-compatible endpoint and model: it routes through a CLI runtime. This
module gives such cards a simple multi-turn Chat Completions surface instead,
persisting each card's single conversation server-side so the floating workbench
panel can resume it across reloads and clear it on demand.

The network call itself is ``memory_models.chat_completion`` — the same code the
memory-processing pipeline uses — so request shape, limits and error handling
stay in one place.
"""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3

from memory_models import chat_completion
from memories import InputError, MAX_MESSAGE_BYTES, checked_database, clean_text

ID = re.compile(r"[a-f0-9]{32}")
# Keep the request bounded on very long cards; the full transcript is still
# persisted, but only the most recent exchanges ride each new turn.
CONTEXT_TURNS = 40

SCHEMA = """
CREATE TABLE IF NOT EXISTS simple_chat_turns(
    scope TEXT NOT NULL,
    preset TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    body TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (scope, preset, seq)
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


class SimpleChat:
    """Per-(mycelium, card) plain Chat Completions conversation."""

    def __init__(self, data_root, library, presets, providers):
        self._path = Path(data_root) / "simple-chat.sqlite3"
        self.library = library
        self.presets = presets
        self.providers = providers

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(checked_database(self._path), timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            with db:
                yield db

    def _scope(self, scope):
        if not isinstance(scope, str) or ID.fullmatch(scope) is None:
            raise KeyError(scope)
        self.library.require_personal(scope)
        return scope

    def _card(self, preset_id):
        if not isinstance(preset_id, str) or ID.fullmatch(preset_id) is None:
            raise InputError("Choose a saved core card to chat with.")
        try:
            return self.presets.get(preset_id)
        except KeyError:
            raise InputError("That core card no longer exists.") from None

    def _card_endpoint(self, preset):
        if self.providers is None or not preset.get("endpoint"):
            raise InputError("This card has no endpoint to chat with; use the agent/IDE chat.")
        if not preset.get("model"):
            raise InputError("This card has no model set; add a model to chat with it here.")
        try:
            base_url, api_key = self.providers.credentials(preset["endpoint"])
        except InputError as error:
            # Missing/unknown endpoint key — surface the store's clear message.
            raise InputError(str(error)) from None
        return base_url, preset["model"], api_key

    @staticmethod
    def _turns(db, scope, preset):
        rows = db.execute(
            "SELECT role, body, created FROM simple_chat_turns WHERE scope=? AND preset=? ORDER BY seq",
            (scope, preset),
        ).fetchall()
        return [{"role": row["role"], "text": row["body"], "created": row["created"]} for row in rows]

    def conversation(self, scope, preset_id):
        scope = self._scope(scope)
        self._card(preset_id)  # validate the card exists
        with self._db() as db:
            return {"turns": self._turns(db, scope, preset_id)}

    def clear(self, scope, preset_id):
        scope = self._scope(scope)
        self._card(preset_id)
        with self._db() as db:
            db.execute("DELETE FROM simple_chat_turns WHERE scope=? AND preset=?", (scope, preset_id))
        return {"turns": []}

    def turn(self, scope, data):
        scope = self._scope(scope)
        if not isinstance(data, dict):
            raise InputError("Send a question for this card.")
        preset_id = data.get("presetId")
        preset = self._card(preset_id)
        question = clean_text(data.get("question"), label="Question", max_bytes=MAX_MESSAGE_BYTES, strip=False)
        base_url, model, api_key = self._card_endpoint(preset)
        if api_key and api_key in question:
            raise InputError("The message contains credential material.")

        with self._db() as db:
            history = self._turns(db, scope, preset_id)
            messages = [{"role": t["role"], "content": t["text"]} for t in history[-CONTEXT_TURNS:]]
            messages.append({"role": "user", "content": question})
            answer = chat_completion(base_url, model, api_key, messages)
            if api_key and api_key in answer:
                raise RuntimeError("The completion provider returned credential material.")
            ask = max((row["seq"] for row in db.execute(
                "SELECT seq FROM simple_chat_turns WHERE scope=? AND preset=?", (scope, preset_id),
            ).fetchall()), default=0)
            created = _now()
            db.execute(
                "INSERT INTO simple_chat_turns(scope,preset,seq,role,body,created) VALUES (?,?,?,?,?,?)",
                (scope, preset_id, ask + 1, "user", question, created),
            )
            db.execute(
                "INSERT INTO simple_chat_turns(scope,preset,seq,role,body,created) VALUES (?,?,?,?,?,?)",
                (scope, preset_id, ask + 2, "assistant", answer, _now()),
            )
            turns = self._turns(db, scope, preset_id)
        return {"reply": answer, "turns": turns}
"""Local memory-sharing decisions for individual core cards."""

from contextlib import closing, contextmanager
import secrets
import sqlite3
import threading

from memories import InputError, checked_database


class MemoryAccess:
    def __init__(self, catalog, *, connect=None):
        self._connect = connect or (lambda: sqlite3.connect(checked_database(catalog)))
        self.catalog = catalog
        self._lock = threading.RLock()
        self._temporary = {}
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS core_memory_access(
                card TEXT PRIMARY KEY, destination TEXT NOT NULL, decision TEXT NOT NULL
                CHECK (decision IN ('allow','deny')))""")

    @contextmanager
    def _db(self):
        with closing(self._connect()) as db, db:
            yield db

    def remembered(self, card_id, destination):
        if card_id is None:
            return None
        with self._db() as db:
            row = db.execute("SELECT decision FROM core_memory_access WHERE card=? AND destination=?",
                             (card_id, destination)).fetchone()
        return row[0] if row else None

    def allowed(self, destination, grant=None, *, card_id=None):
        if not destination:
            return False
        with self._lock:
            if isinstance(grant, str) and self._temporary.get(grant) == (card_id, destination):
                return True
            return self.remembered(card_id, destination) == "allow"

    def choose(self, card_id, destination, decision, remember):
        if decision not in ("allow", "deny") or type(remember) is not bool:
            raise InputError("Choose OK or Cancel and whether to remember your choice.")
        if remember and not card_id:
            raise InputError("Save a core card to remember its memory access choice.")
        with self._lock:
            if remember:
                self._clear_grants(card_id)
                with self._db() as db:
                    db.execute("INSERT OR REPLACE INTO core_memory_access VALUES (?,?,?)",
                               (card_id, destination, decision))
                return None
            if decision == "allow":
                grant = secrets.token_urlsafe(32)
                self._temporary[grant] = (card_id, destination)
                return grant
            return None

    def release(self, grant):
        if not isinstance(grant, str):
            raise InputError("Invalid temporary memory permission.")
        with self._lock:
            self._temporary.pop(grant, None)

    def _clear_grants(self, card_id):
        self._temporary = {grant: pair for grant, pair in self._temporary.items() if pair[0] != card_id}

    def forget(self, card_id):
        with self._lock, self._db() as db:
            db.execute("DELETE FROM core_memory_access WHERE card=?", (card_id,))
            self._clear_grants(card_id)

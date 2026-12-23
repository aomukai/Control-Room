"""Remembered memory-notice preferences for individual core cards.

The notice that a model will read this mind's memories is informational and
never blocks a turn. A row here records only *that the user asked not to be
reminded again* for one core card and one destination; it grants no access and
refuses no access. A 'deny' row written by an older build is kept as history
and behaves exactly like no row at all: the notice is shown and the turn runs.
"""

from contextlib import closing, contextmanager
import sqlite3

from memories import InputError, checked_database


class MemoryAccess:
    def __init__(self, catalog, *, connect=None):
        self._connect = connect or (lambda: sqlite3.connect(checked_database(catalog)))
        self.catalog = catalog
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

    def muted(self, card_id, destination):
        """Whether the user asked not to be reminded again for this card."""
        return self.remembered(card_id, destination) == "allow"

    def remember(self, card_id, destination):
        """Stop reminding about this core card's memory access to a destination."""
        if not card_id:
            raise InputError("Save a core card to stop reminding you about it.")
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO core_memory_access VALUES (?,?,?)",
                       (card_id, destination, "allow"))

    def forget(self, card_id):
        with self._db() as db:
            db.execute("DELETE FROM core_memory_access WHERE card=?", (card_id,))

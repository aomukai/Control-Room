"""Reduce outcome events into association evidence, end to end."""

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from memory_associations import reduce_events, sync_scope
from memories import Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class ReduceEventsTest(unittest.TestCase):
    def test_only_used_and_confirmed_cofire_counts(self):
        events = [
            {"turn": "t1", "memory": "b", "kind": "used", "created": "2026-01-01T00:00:01+00:00"},
            {"turn": "t1", "memory": "a", "kind": "used", "created": "2026-01-01T00:00:02+00:00"},
            {"turn": "t1", "memory": "c", "kind": "requested", "created": "2026-01-01T00:00:03+00:00"},
            {"turn": "t2", "memory": "a", "kind": "confirmed", "created": "2026-01-01T00:00:04+00:00"},
            {"turn": "t2", "memory": "b", "kind": "confirmed", "created": "2026-01-01T00:00:05+00:00"},
            {"turn": "t3", "memory": "b", "kind": "used", "created": "2026-01-01T00:00:06+00:00"},
            {"turn": "t3", "memory": "c", "kind": "used", "created": "2026-01-01T00:00:07+00:00"},
            {"turn": "t4", "memory": "a", "kind": "used", "created": "2026-01-01T00:00:08+00:00"},
        ]
        edges = reduce_events(events)
        self.assertEqual(len(edges), 2)
        first, second = edges
        self.assertEqual((first["a"], first["b"]), ("a", "b"))
        self.assertEqual((first["used"], first["confirmed"]), (2, 1))
        self.assertEqual(first["turns"], ["t1", "t2"])
        self.assertEqual(first["first_time"], "2026-01-01T00:00:01+00:00")
        self.assertEqual(first["updated"], "2026-01-01T00:00:05+00:00")
        self.assertEqual((second["a"], second["b"], second["used"], second["confirmed"]), ("b", "c", 1, 0))

    def test_single_memory_or_activation_only_turns_make_no_edges(self):
        events = [
            {"turn": "t1", "memory": "a", "kind": "used"},
            {"turn": "t2", "memory": "a", "kind": "activated"},
            {"turn": "t2", "memory": "b", "kind": "activated"},
        ]
        self.assertEqual(reduce_events(events), [])


class SyncScopeTest(unittest.TestCase):
    def setUp(self):
        if not (SOURCE / "mycelium" / "associations.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.library = Library(Path(self._tmp.name) / "data", SOURCE)
        self.scope = self.library.start_personal_ai("Tester")["id"]
        self.a = self.library.capture(self.scope, "first fact about apples")["id"]
        self.b = self.library.capture(self.scope, "second fact about apples")["id"]

    def tearDown(self):
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def _chat_db(self, rows, turns=("t1", "t2")):
        path = self.library.root / f"chat-{self.scope}.sqlite3"
        db = sqlite3.connect(path)
        try:
            db.executescript(
                "CREATE TABLE turns(id TEXT PRIMARY KEY, state TEXT NOT NULL);"
                "CREATE TABLE memory_events(id INTEGER PRIMARY KEY AUTOINCREMENT, turn TEXT NOT NULL,"
                " memory TEXT NOT NULL, kind TEXT NOT NULL, channel TEXT NOT NULL, detail TEXT, created TEXT NOT NULL);")
            db.executemany("INSERT INTO turns VALUES (?,?)", [(turn, "complete") for turn in turns])
            db.executemany("INSERT INTO memory_events(turn,memory,kind,channel,created) VALUES (?,?,?,?,?)", rows)
            db.commit()
        finally:
            db.close()

    def test_memories_recall_expands_one_weighted_association_slot(self):
        c = self.library.capture(self.scope, "cobalt lighthouse schematics")["id"]
        a = self.library.capture(self.scope, "harbor beacon maintenance")["id"]
        b = self.library.capture(self.scope, "unrelated garden notes")["id"]
        with self.library.open(self.scope) as store:
            self.library.associations.record(store, [(c, a), (c, b)], "used")
            self.library.associations.record(store, [(c, a)], "confirmed")
        found = self.library.memories(self.scope, "cobalt lighthouse", limit=2)
        self.assertEqual(found[0]["id"], c)
        self.assertEqual(found[1]["id"], a)

    def test_sync_scope_applies_age_discount_to_stale_edges(self):
        self._chat_db([
            ("t1", self.a, "used", "answer_citation", "2026-01-01T00:00:00+00:00"),
            ("t1", self.b, "used", "answer_citation", "2026-01-01T00:00:01+00:00"),
        ], turns=("t1",))
        sync_scope(self.library, self.scope, apply=True,
                   now="2026-02-01T00:00:00+00:00", decay_half_life_days=30)
        with self.library.open(self.scope) as store:
            entries = self.library.associations.all_entries(store)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["used"], 1)
        self.assertEqual(entries[0]["weight"], 0.5)

    def test_sync_scope_rebuilds_the_mycelium_association_table_idempotently(self):
        self._chat_db([
            ("t1", self.a, "used", "answer_citation", "2026-01-01T00:00:01+00:00"),
            ("t1", self.b, "used", "answer_citation", "2026-01-01T00:00:02+00:00"),
            ("t2", self.a, "confirmed", "outcome_review", "2026-01-01T00:00:03+00:00"),
            ("t2", self.b, "confirmed", "outcome_review", "2026-01-01T00:00:04+00:00"),
            ("t2", "00000000000000000000000000000000", "confirmed", "outcome_review", "2026-01-01T00:00:05+00:00"),
        ])
        report = sync_scope(self.library, self.scope, apply=True, now="2026-01-01T00:00:09+00:00")
        self.assertEqual(len(report["edges"]), 1)
        self.assertEqual(report["written"], 1)
        with self.library.open(self.scope) as store:
            entries = self.library.associations.all_entries(store)
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["used"], entries[0]["confirmed"]), (2, 1))
        second = sync_scope(self.library, self.scope, apply=True, now="2026-01-01T00:00:10+00:00")
        self.assertEqual(second["written"], 1)
        with self.library.open(self.scope) as store:
            self.assertEqual(len(self.library.associations.all_entries(store)), 1)

    def test_recall_excerpt_carries_the_core_and_its_seal_state_at_capture(self):
        # The mind sees a bounded excerpt of provenance: the producing core and
        # whether it was sealed when the experience was recorded, nothing more.
        self.library.capture(self.scope, "sealed fact", provenance={
            "scopeId": self.scope, "core": "Chatty", "coreSealed": True, "secretField": "drop"})
        self.library.capture(self.scope, "unsealed fact", provenance={
            "scopeId": self.scope, "core": "Chatty", "coreSealed": False})
        self.library.capture(self.scope, "unknown fact", provenance={
            "scopeId": self.scope, "core": "Chatty"})
        excerpts = {entry["text"]: entry.get("provenance", {})
                    for entry in self.library.memories(self.scope)}
        sealed = excerpts["sealed fact"]
        self.assertEqual(sealed["core"], "Chatty")
        self.assertIs(sealed["coreSealed"], True)
        self.assertNotIn("secretField", sealed)
        self.assertIs(excerpts["unsealed fact"]["coreSealed"], False)
        self.assertNotIn("coreSealed", excerpts["unknown fact"])
        # A later capture from the same core records its own state; an earlier
        # experience keeps the seal state it was captured with, across a reopen.
        reopened = Library(self.library.root, SOURCE)
        after = {entry["text"]: entry.get("provenance", {}) for entry in reopened.memories(self.scope)}
        self.assertIs(after["unsealed fact"]["coreSealed"], False)
        self.assertIs(after["sealed fact"]["coreSealed"], True)


if __name__ == "__main__":
    unittest.main()

"""Consolidating legacy fragmented cells into one sealed cell per memory."""
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

from consolidate_cells import consolidate, load_memory

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


@unittest.skipUnless((SOURCE / "mycelium/store.py").is_file(), "requires Mycelium")
class ConsolidateTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.memory = load_memory(SOURCE)
        sys.path.insert(0, str(SOURCE))
        from mycelium.store import Store
        self.path = self.root / "memory.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        # Legacy fragmented cluster: 3 old cells of one memory.
        self.text = "one logical memory that used to live in several cells. " * 4
        chunks, used, chunk = [], 0, ""
        for ch in self.text:
            size = len(ch.encode())
            if used + size > 96:
                chunks.append(chunk); chunk = ""; used = 0
            chunk += ch; used += size
        if chunk:
            chunks.append(chunk)
        key = "a" * 32
        for i, part in enumerate(chunks):
            self.store.teach(key if not i else f"{key}-{i:04d}", part, key, None, "conversation/x", "2026-01-01T00:00:00Z")
        self.store.db.execute("CREATE TABLE IF NOT EXISTS memory_provenance (id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)")
        self.store.db.execute("INSERT INTO memory_provenance VALUES (?,?)", (key, '{"scopeId":"a"}'))
        # Already consolidated cluster.
        self.done_text = "already one cell"
        self.store.teach_cell("b" * 32, self.done_text, "b" * 32, None, "source", "2026-01-01T00:00:00Z")
        # Corrupt legacy cluster must be left alone.
        self.bad = "c" * 32
        blob, length, _digest = self.memory.learn("good")
        self.store.db.execute(
            "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?)",
            (self.bad, self.memory.READER, blob, self.memory.hashlib.sha256(blob).hexdigest(),
             "bad", length, self.bad, None, "2026-01-01T00:00:00+00:00", "source"))
        self.store.db.commit()

    def test_dry_run_does_not_modify_and_apply_consolidates(self):
        before = self.path.read_bytes()
        stats = consolidate(self.path, self.memory, apply=False)
        self.assertEqual(before, self.path.read_bytes())
        self.assertGreaterEqual(stats["consolidated"], 1)
        self.assertEqual(stats["applied"], 0)
        self.assertGreater(stats["reasons"].get("unreadable:" + "payload mismatch", 0), 0)

        stats = consolidate(self.path, self.memory, apply=True)
        self.assertEqual(stats["applied"], stats["consolidated"])
        rows = self.store.db.execute(
            "SELECT id,reader FROM memories WHERE cluster=? ORDER BY id", ("a" * 32,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "a" * 32)
        self.assertEqual(rows[0]["reader"], self.memory.BIT_READER)
        self.assertEqual(self.store.recall("a" * 32)["text"], self.text)
        self.assertEqual(self.store.recall("b" * 32)["text"], self.done_text)
        with self.assertRaises(ValueError):
            self.store.recall(self.bad)
        self.assertEqual(self.store.db.execute(
            "SELECT payload_hash, reader FROM memories WHERE id=?", (self.bad,)).fetchone()[0], "bad")
        self.assertEqual(self.store.db.execute(
            "SELECT COUNT(*) FROM links WHERE src LIKE 'a%' OR dst LIKE 'a%'").fetchone()[0], 0)
        self.assertEqual(self.store.db.execute(
            "SELECT snapshot FROM memory_provenance WHERE id=?", ("a" * 32,)).fetchone()[0], '{"scopeId":"a"}')
        # Idempotent: second application changes nothing.
        stats2 = consolidate(self.path, self.memory, apply=True)
        self.assertEqual(stats2["applied"], 0)


if __name__ == "__main__":
    unittest.main()

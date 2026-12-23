"""The durable storage-operation record over a disposable catalog connection."""
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from memories import InputError
import storage_operations as operations


class StorageOperations(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "catalog.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)

    def test_no_operation_reports_none(self):
        self.assertIsNone(operations.status(self.db))

    def test_begin_step_finish_status_clear_round_trip(self):
        with self.db:
            operations.begin(self.db, "cutover", scope="a" * 32, target="/mnt/data/x",
                             steps=("drain", "stop", "migrate"))
        record = operations.status(self.db)
        self.assertEqual(record["operation"], "cutover")
        self.assertEqual(record["scope"], "a" * 32)
        self.assertEqual(record["target"], "/mnt/data/x")
        self.assertEqual(record["state"], "running")
        self.assertEqual([s["name"] for s in record["steps"]], ["drain", "stop", "migrate"])
        self.assertTrue(all(isinstance(s["at"], str) and s["at"] for s in record["steps"]))
        self.assertIsNone(record["error"])
        self.assertIsNone(record["restart"])

        with self.db:
            operations.step(self.db, "migrate", state="copied")
            operations.step(self.db, "activate", state="failed", error="drop-in write refused")
        record = operations.status(self.db)
        self.assertEqual(record["state"], "running")
        tail = record["steps"][-2:]
        self.assertEqual(tail[0]["name"], "migrate")
        self.assertEqual(tail[0]["state"], "copied")
        self.assertEqual(tail[1]["error"], "drop-in write refused")

        with self.db:
            operations.finish(self.db, state="failed", error="cutover failed",
                              restart={"reason": "restart the host", "argv": ["systemctl", "--user", "start"]})
        record = operations.status(self.db)
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["error"], "cutover failed")
        self.assertEqual(record["restart"]["reason"], "restart the host")

        with self.db:
            operations.clear(self.db)
        self.assertIsNone(operations.status(self.db))

    def test_begin_replaces_the_previous_record(self):
        with self.db:
            operations.begin(self.db, "migrate", scope="a" * 32)
            operations.begin(self.db, "restore", scope="b" * 32)
        record = operations.status(self.db)
        self.assertEqual((record["operation"], record["scope"]), ("restore", "b" * 32))
        self.assertEqual(record["steps"], [])

    def test_step_without_an_operation_is_refused(self):
        with self.db:
            with self.assertRaises(InputError):
                operations.step(self.db, "drain")

    def test_corrupt_columns_degrade_rather_than_fail(self):
        with self.db:
            operations.begin(self.db, "cutover")
            self.db.execute("UPDATE storage_operation SET steps=?, restart=? WHERE singleton=1",
                            ("{not json", "[also not json"))
        record = operations.status(self.db)
        self.assertEqual(record["steps"], "{not json")
        self.assertEqual(record["restart"], "[also not json")

    def test_a_non_list_steps_column_reads_as_empty(self):
        with self.db:
            operations.begin(self.db, "cutover")
            operations.step(self.db, "drain")
            self.db.execute("UPDATE storage_operation SET steps=? WHERE singleton=1", (json.dumps({"a": 1}),))
        self.assertEqual(operations.status(self.db)["steps"], [])

    def test_status_creates_the_table_when_it_is_absent(self):
        self.assertFalse(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_operation'").fetchone())
        self.assertIsNone(operations.status(self.db))
        self.assertTrue(self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_operation'").fetchone())


if __name__ == "__main__":
    unittest.main()

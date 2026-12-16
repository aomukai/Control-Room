"""Add, switch, scan, restore and delete minds in a disposable Library."""
import os
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from memories import InputError, Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class MindsTest(unittest.TestCase):
    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "data"
        self.library = Library(self.root, SOURCE)
        self.scope = self.library.start_personal_ai("Alpha")["id"]

    def tearDown(self):
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def _drop_identity(self, scope):
        with closing(sqlite3.connect(self.library.catalog)) as db, db:
            row = db.execute("SELECT identity FROM identity_bindings WHERE scope=?", (scope,)).fetchone()
            db.execute("DELETE FROM identity_bindings WHERE scope=?", (scope,))
            if row:
                db.execute("DELETE FROM identities WHERE id=?", (row[0],))

    def test_add_mind_registers_without_switching(self):
        work = self.library.add_mind("Work")
        self.assertNotEqual(work["id"], self.scope)
        self.assertEqual(self.library.personal_ai()["id"], self.scope)
        names = [item["identity"]["name"] for item in self.library.minds()]
        self.assertEqual(names, ["Alpha", "Work"])
        work_row = next(item for item in self.library.minds() if item["id"] == work["id"])
        self.assertEqual(work_row["memoryCount"], 0)
        self.assertEqual(work_row["memoryBreakdown"], {"generated": 0, "conversation": 0, "other": 0})
        self.assertTrue(work_row["createdAt"])
        self.assertTrue((self.root / f"{work['id']}.sqlite3").is_file())
        with closing(sqlite3.connect(self.library.catalog)) as db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM identity_bindings WHERE scope=?", (work["id"],)
            ).fetchone())

    def test_add_mind_rejects_case_insensitive_duplicate(self):
        with self.assertRaises(InputError):
            self.library.add_mind(" alpha ")

    def test_switch_mind_changes_active(self):
        work = self.library.add_mind("Work")
        switched = self.library.switch_mind(work["id"])
        self.assertEqual(switched["id"], work["id"])
        self.assertEqual(self.library.personal_ai()["id"], work["id"])
        self.assertEqual(self.library.switch_mind(self.scope)["id"], self.scope)

    def test_scan_and_restore_unregistered_store(self):
        beta = self.library.add_mind("Beta")
        self._drop_identity(beta["id"])
        anomalies = self.library.scan_anomalies()
        found = next(item for item in anomalies if item["id"] == beta["id"])
        self.assertEqual(found["kind"], "unregistered")
        self.assertTrue(found["hasStore"])
        restored = self.library.restore_mind(beta["id"], "Beta Restored")
        self.assertEqual(restored["identity"]["name"], "Beta Restored")
        self.assertEqual(self.library.personal_ai()["id"], self.scope)
        self.assertNotIn(beta["id"], [item["id"] for item in self.library.scan_anomalies()])

    def test_orphan_store_is_detected_and_deleted(self):
        orphan = "a" * 32
        shutil.copyfile(self.root / f"{self.scope}.sqlite3", self.root / f"{orphan}.sqlite3")
        anomalies = self.library.scan_anomalies()
        self.assertIn((orphan, "orphan"), [(item["id"], item["kind"]) for item in anomalies])
        self.library.delete_anomaly(orphan)
        self.assertFalse((self.root / f"{orphan}.sqlite3").exists())

    def test_delete_unregistered_store_cleans_files_and_row(self):
        beta = self.library.add_mind("Beta")
        self._drop_identity(beta["id"])
        self.assertTrue((self.root / f"{beta['id']}.sqlite3").is_file())
        self.library.delete_anomaly(beta["id"])
        self.assertFalse((self.root / f"{beta['id']}.sqlite3").exists())
        self.assertEqual([item for item in self.library.scan_anomalies() if item["id"] == beta["id"]], [])
        with closing(sqlite3.connect(self.library.catalog)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM mycelia WHERE id=?", (beta["id"],)).fetchone())


if __name__ == "__main__":
    unittest.main()

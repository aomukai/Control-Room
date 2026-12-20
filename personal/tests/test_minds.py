"""Add, switch, scan, restore and delete minds in a disposable Library."""
import json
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

    @property
    def mycelium(self):
        return Path(self._tmp.name) / "mycelium"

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


    def test_manifest_layout_and_display_only_rename(self):
        # Acceptance 1: minds created before M is configured stay legacy; a mind
        # created afterwards is manifest; renaming changes the display name only.
        work = self.library.add_mind("Work")
        for item in self.library.minds():
            self.assertEqual(item["layout"], "legacy")
            self.assertIsNone(item["slug"])
            self.assertEqual(item["path"], str(self.root / f"{item['id']}.sqlite3"))

        library = Library(self.root, SOURCE, mycelium_root=self.mycelium)
        third = library.add_mind("Third")
        rows = {item["id"]: item for item in library.minds()}
        self.assertEqual(sorted(rows), sorted([self.scope, work["id"], third["id"]]))
        self.assertEqual(rows[third["id"]]["layout"], "manifest")
        self.assertEqual(rows[third["id"]]["slug"], "third")
        self.assertEqual(rows[third["id"]]["path"], str(self.mycelium / "third" / "store.sqlite3"))
        self.assertTrue((self.mycelium / "third" / "store.sqlite3").is_file())
        self.assertFalse((self.root / f"{third['id']}.sqlite3").exists())
        self.assertEqual(rows[self.scope]["layout"], "legacy")
        self.assertEqual(rows[work["id"]]["layout"], "legacy")

        manifest = json.loads((self.mycelium / "third" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["kind"], "control-room.mycelium")
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["id"], third["id"])
        self.assertEqual(manifest["store"]["path"], "store.sqlite3")
        self.assertEqual(manifest["identity"]["name"], "Third")

        original = rows[third["id"]]
        library.switch_mind(third["id"])
        renamed = library.rename_personal_ai("Third Renamed")
        after = next(item for item in library.minds() if item["id"] == third["id"])
        self.assertEqual(renamed["identity"]["id"], original["identity"]["id"])
        self.assertEqual(after["identity"]["id"], original["identity"]["id"])
        self.assertEqual(after["identity"]["name"], "Third Renamed")
        self.assertEqual(after["path"], original["path"])
        self.assertEqual(after["layout"], "manifest")
        self.assertEqual(after["slug"], "third")
        self.assertTrue((self.mycelium / "third" / "store.sqlite3").is_file())
        refreshed = json.loads((self.mycelium / "third" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(refreshed["id"], third["id"])
        self.assertEqual(refreshed["identity"]["name"], "Third Renamed")
        self.assertEqual(refreshed["created"], manifest["created"])

        # The NFKC-casefolded name key is the collision key, across layouts.
        with self.assertRaises(InputError):
            library.add_mind("Ｔｈｉｒｄ")
        with self.assertRaises(InputError):
            library.add_mind(" alpha ")

    def test_fresh_data_root_adopts_manifest_minds(self):
        # Acceptance 2: a fresh data root pointed at a copy of M discovers both
        # minds by manifest, keeps their ids, binds exactly one active mind and
        # never mixes their stores.
        library = Library(self.root, SOURCE, mycelium_root=self.mycelium)
        first = library.add_mind("First")
        second = library.add_mind("Second")
        library.switch_mind(first["id"])
        library.capture(first["id"], "only in the first mind", operation_id="op-first")

        copy = Path(self._tmp.name) / "mycelium-copy"
        shutil.copytree(self.mycelium, copy)
        fresh = Library(Path(self._tmp.name) / "fresh", SOURCE, mycelium_root=copy)

        adopted = fresh.minds()
        self.assertEqual({item["id"] for item in adopted}, {first["id"], second["id"]})
        self.assertEqual({item["identity"]["name"] for item in adopted}, {"First", "Second"})
        for item in adopted:
            self.assertEqual(item["layout"], "manifest")
            self.assertEqual(Path(item["path"]).parent.parent, copy)
        self.assertEqual(sorted(item["memoryCount"] for item in adopted), [0, 1])
        self.assertEqual([item["id"] for item in adopted if item["active"]], [first["id"]])
        self.assertEqual(fresh.personal_ai()["id"], first["id"])
        with closing(sqlite3.connect(fresh.catalog)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM personal_ai").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM identity_bindings").fetchone()[0], 2)
        self.assertEqual(fresh.capture(first["id"], "second memory", operation_id="op-fresh")["text"],
                         "second memory")

        # A store copied in without a manifest is an orphan with no name.
        orphan = "b" * 32
        shutil.copyfile(copy / "first" / "store.sqlite3", copy / f"{orphan}.sqlite3")
        found = next(item for item in fresh.scan_anomalies() if item["id"] == orphan)
        self.assertEqual(found["kind"], "orphan")
        self.assertEqual(found["name"], "")

    def test_legacy_installation_is_unchanged(self):
        # Acceptance 3: with M == D and no manifest rows nothing changes.
        work = self.library.add_mind("Work")
        self.library.capture(self.scope, "a legacy memory", operation_id="legacy-op")
        self.assertEqual(self.library.mycelium_root, self.root)
        self.assertTrue((self.root / f"{self.scope}.sqlite3").is_file())
        self.assertTrue((self.root / f"{work['id']}.sqlite3").is_file())
        self.assertEqual(list(self.root.rglob("manifest.json")), [])
        for item in self.library.minds():
            self.assertEqual(item["layout"], "legacy")
            self.assertIsNone(item["slug"])
        self.assertEqual(self.library.layout(self.scope), "legacy")
        self.assertEqual(self.library.store_path(self.scope), self.root / f"{self.scope}.sqlite3")
        self.assertEqual(self.library.state_path(self.scope, "chat"), self.root / f"chat-{self.scope}.sqlite3")
        self.assertIsNone(self.library.manifest_path(self.scope))

        reopened = Library(self.root, SOURCE)
        self.assertEqual([item["id"] for item in reopened.minds()],
                         [item["id"] for item in self.library.minds()])
        self.assertEqual(sorted(item["memoryCount"] for item in reopened.minds()), [0, 1])
        self.assertEqual(reopened.discover_minds(), [])
        self.assertEqual(reopened.scan_anomalies(), [])


if __name__ == "__main__":
    unittest.main()

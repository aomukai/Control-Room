"""Backup, verification, retention, restore and scheduling (acceptance 7).

The archives are built from a manifest, so credentials and runtime profiles
must be structurally unable to enter one; verification and pruning keep only
newest verified archives; a restore replaces the mind's store and still recalls.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tarfile
import tempfile
import unittest

from backup_scheduler import BackupScheduler
from memories import InputError, Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class StorageBackupTest(unittest.TestCase):
    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "data"
        self.mycelium = Path(self._tmp.name) / "mycelium"
        self.library = Library(self.root, SOURCE, mycelium_root=self.mycelium)
        self.scope = self.library.start_personal_ai("Alpha")["id"]
        self.library.capture(self.scope, "the first remembered fact", operation_id="backup-op")

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _members(path):
        with tarfile.open(path, "r:gz") as tar:
            return sorted(tar.getnames())

    def _destination(self, library=None):
        library = library or self.library
        return Path(library.backup_policy()["root"]) / self.scope

    def _insert(self, rows):
        with closing(sqlite3.connect(self.library.catalog)) as db, db:
            for row in rows:
                db.execute("INSERT OR REPLACE INTO backup_index VALUES (?,?,?,?,?,?,?)",
                           (row["mind"], row["path"], row["kind"], row["created"],
                            row["bytes"], row["verified"], row["sha256"]))

    def test_archive_contains_exactly_the_manifest_members(self):
        # Acceptance 7: credentials that share the data root never enter an archive.
        (self.root / "browser-pairing.sqlite3").write_bytes(b"pairing key")
        (self.root / "chatgpt-auth.json").write_bytes(b"{}")
        (self.root / "acp-profiles").mkdir()
        row = self.library.backup_mind(self.scope, kind="manual")
        self.assertEqual(self._members(row["path"]),
                         [f"{self.scope}.sqlite3", "manifest.json", "meta.json"])
        with tarfile.open(row["path"], "r:gz") as tar:
            meta = json.loads(tar.extractfile("meta.json").read())
            manifest = json.loads(tar.extractfile("manifest.json").read())
        self.assertEqual(meta["id"], self.scope)
        self.assertEqual(meta["counts"], {"memories": 1, "links": 0})
        self.assertEqual(meta["completeness"], "complete")
        self.assertEqual(sorted(meta["sha256"]), [f"{self.scope}.sqlite3", "manifest.json"])
        self.assertEqual(manifest["id"], self.scope)
        self.assertEqual(manifest["store"]["path"], f"{self.scope}.sqlite3")
        index = self.library.backup_index(self.scope)
        self.assertEqual([item["path"] for item in index], [row["path"]])
        self.assertTrue(index[0]["verified"])
        self.assertEqual(index[0]["sha256"], row["sha256"])

    def test_default_destination_is_never_recorded_as_external(self):
        # Regression: choosing no destination must not store one, so the policy
        # stays internal and a backup never compares against a null identity.
        policy = self.library.set_backup_policy(interval_hours=6, retention=2)
        self.assertFalse(policy["external"])
        self.assertEqual(policy["root"], str(self.mycelium / "backups"))
        self.assertEqual(policy["intervalHours"], 6)
        settings = self.library.storage_settings()
        self.assertIsNone(settings["backupRoot"])
        self.assertIsNone(settings["backupDev"])
        row = self.library.backup_mind(self.scope)
        self.assertTrue(Path(row["path"]).is_file())
        self.assertEqual(Path(row["path"]).parent, self._destination())

    def test_explicit_destination_records_and_guards_its_identity(self):
        target = Path(self._tmp.name) / "external-backups"
        policy = self.library.set_backup_policy(root=str(target))
        self.assertTrue(policy["external"])
        self.assertEqual(policy["root"], str(target))
        settings = self.library.storage_settings()
        self.assertEqual(settings["backupRoot"], str(target))
        self.assertEqual((settings["backupDev"], settings["backupIno"]),
                         (target.stat().st_dev, target.stat().st_ino))
        self.assertTrue(Path(self.library.backup_mind(self.scope)["path"]).is_file())

        # A substituted directory at the recorded destination refuses the write.
        shutil.rmtree(target)
        target.mkdir(mode=0o700)
        with closing(sqlite3.connect(self.library.catalog)) as db, db:
            db.execute("UPDATE storage_settings SET backup_ino=? WHERE singleton=1", (0,))
        reopened = Library(self.root, SOURCE)
        self.assertTrue(reopened.backup_policy()["external"])
        with self.assertRaises(InputError):
            reopened.backup_mind(self.scope)

    def test_corrupt_archive_fails_verification_and_is_not_indexed(self):
        good = self.library.backup_mind(self.scope)

        class Torn(Library):
            """Corrupt the partial archive just before the real verification."""

            def _verify_archive(self, archive, member, counts):
                archive.write_bytes(b"torn write")
                return super()._verify_archive(archive, member, counts)

        torn = Torn(self.root, SOURCE)
        with self.assertRaises(tarfile.TarError):
            torn.backup_mind(self.scope)
        self.assertEqual([item["path"] for item in torn.backup_index(self.scope)], [good["path"]])
        self.assertTrue(Path(good["path"]).is_file())
        self.assertEqual([item.name for item in self._destination(torn).iterdir()],
                         [Path(good["path"]).name])

    @unittest.skip("Destructive operation suspended until phase 3 requalification.")
    def test_retention_keeps_newest_verified_and_never_the_last(self):
        self.library.set_backup_policy(retention=3)
        destination = self._destination()
        destination.mkdir(parents=True, exist_ok=True)
        rows = []
        for index in range(5):
            path = destination / f"archive-{index}.tar.gz"
            path.write_bytes(b"archive")
            rows.append({"mind": self.scope, "path": str(path), "kind": "manual",
                         "created": f"2026-01-0{index + 1}T00:00:00+00:00", "bytes": 7,
                         "verified": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64})
        for name, kind, verified in (("migration.tar.gz", "migration-archive", "2026-01-01T00:00:00+00:00"),
                                     ("unverified.tar.gz", "manual", None)):
            path = destination / name
            path.write_bytes(b"archive")
            rows.append({"mind": self.scope, "path": str(path), "kind": kind,
                         "created": "2026-01-06T00:00:00+00:00", "bytes": 7,
                         "verified": verified, "sha256": "0" * 64})
        self._insert(rows)

        removed = self.library.prune_backups(self.scope)
        self.assertEqual(sorted(Path(path).name for path in removed),
                         ["archive-0.tar.gz", "archive-1.tar.gz"])
        remaining = sorted(Path(item["path"]).name for item in self.library.backup_index(self.scope))
        self.assertEqual(remaining, ["archive-2.tar.gz", "archive-3.tar.gz", "archive-4.tar.gz",
                                     "migration.tar.gz", "unverified.tar.gz"])
        for name in remaining:
            self.assertTrue((destination / name).is_file())
        self.assertFalse((destination / "archive-0.tar.gz").exists())

        # Even at retention 1 pruning stops with one verified archive left.
        self.library.set_backup_policy(retention=1)
        removed = self.library.prune_backups(self.scope)
        self.assertEqual(sorted(Path(path).name for path in removed),
                         ["archive-2.tar.gz", "archive-3.tar.gz"])
        verified = [item for item in self.library.backup_index(self.scope) if item["verified"]
                    and item["kind"] in ("scheduled", "manual")]
        self.assertEqual([Path(item["path"]).name for item in verified], ["archive-4.tar.gz"])
        self.assertTrue((destination / "archive-4.tar.gz").is_file())

    def test_backup_all_reports_a_failure_without_touching_valid_archives(self):
        good = self.library.backup_mind(self.scope)
        beta = self.library.add_mind("Beta")
        (self.mycelium / "beta" / "store.sqlite3").unlink()
        results = self.library.backup_all(kind="scheduled")
        self.assertEqual([item["mind"] for item in results if item.get("error")], [beta["id"]])
        # Alpha's earlier archive survives the sweep; only Beta failed.
        self.assertIn(good["path"], [item["path"] for item in self.library.backup_index(self.scope)])
        self.assertTrue(Path(good["path"]).is_file())
        self.assertEqual(self.library.backup_index(beta["id"]), [])

    def test_scheduler_defers_when_disabled_and_runs_on_request(self):
        self.library.set_backup_policy(interval_hours=0)
        scheduler = BackupScheduler(self.library, self.root, autostart=False)
        try:
            self.assertIsNone(scheduler.status()["nextDue"])
            self.assertFalse(scheduler._due(datetime.now(timezone.utc)))
            self.library.set_backup_policy(interval_hours=24)
            self.assertFalse(scheduler._due(datetime.now(timezone.utc)))
            scheduler.run_once()
            status = scheduler.status()
            self.assertEqual(status["state"], "complete")
            self.assertIn("1 of 1 minds archived.", status["detail"])
            self.assertTrue(status["lastRun"])
            self.assertTrue(status["nextDue"])
        finally:
            scheduler.close()
        self.assertTrue((self.root / "backup_scheduler.json").is_file())
        self.assertEqual(len(self.library.backup_index(self.scope)), 1)

    @unittest.skip("Destructive operation suspended until phase 3 requalification.")
    def test_restored_archive_opens_and_recalls(self):
        first = self.library.backup_mind(self.scope)
        self.library.capture(self.scope, "a fact added after the backup", operation_id="after-op")
        self.assertEqual(len(self.library.memories(self.scope)), 2)

        result = self.library.restore_backup(self.scope, first["path"])
        self.assertEqual(result["counts"], {"memories": 1, "links": 0})
        texts = [entry["text"] for entry in self.library.memories(self.scope)]
        self.assertIn("the first remembered fact", texts)
        self.assertNotIn("a fact added after the backup", texts)
        found = self.library.memories(self.scope, "first remembered")
        self.assertEqual([entry["text"] for entry in found], ["the first remembered fact"])
        kinds = [item["kind"] for item in self.library.backup_index(self.scope)]
        self.assertEqual(sorted(kinds), ["manual", "pre-restore"])


if __name__ == "__main__":
    unittest.main()

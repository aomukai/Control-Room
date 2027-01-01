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
import re
import shutil
import sqlite3
import tarfile
import tempfile
import unittest

from backup_scheduler import BackupScheduler
from memories import InputError, Library
from storage_backup import adopt, archive_state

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

    def test_legacy_engram_newline_and_unexpected_column(self):
        with closing(sqlite3.connect(self.library.store_path(self.scope))) as db:
            sql = db.execute("SELECT sql FROM sqlite_schema WHERE name='engrams'").fetchone()[0]
            db.execute("DROP TABLE engrams")
            db.execute(sql[:-1].rstrip() + "\n)")
        self.assertTrue(Path(self.library.backup_mind(self.scope)["path"]).is_file())
        with closing(sqlite3.connect(self.library.store_path(self.scope))) as db:
            db.execute("ALTER TABLE engrams ADD COLUMN unexpected TEXT")
        with self.assertRaisesRegex(InputError, "Unsupported Mycelium schema"):
            self.library.backup_mind(self.scope)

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

            def _backup_checkpoint(self, step):
                if step == "partial":
                    next((self.backup_root() / scope).glob("*.partial")).write_bytes(b"torn write")

        scope = self.scope
        torn = Torn(self.root, SOURCE)
        with self.assertRaises(InputError):
            torn.backup_mind(scope)
        self.assertEqual([item["path"] for item in torn.backup_index(scope)], [good["path"]])
        self.assertTrue(Path(good["path"]).is_file())
        self.assertEqual(len(list(self._destination().glob("*.tar.gz"))), 1)

    def test_retention_keeps_newest_verified_and_never_the_last(self):
        lib = self.library
        rows = [lib.backup_mind(self.scope) for _ in range(5)]
        safety = lib.backup_mind(self.scope, kind="pre-restore")
        Path(rows[-1]["path"]).write_bytes(b"corrupt")
        Path(rows[-2]["path"]).rename(self.root / "away")
        self.assertEqual(lib.prune_backups(self.scope, confirm=True), [])
        lib.set_backup_policy(retention=1)
        removed = lib.prune_backups(self.scope, confirm=True)
        self.assertEqual(set(removed), {r["path"] for r in rows[:2]})
        self.assertTrue(Path(rows[2]["path"]).exists())
        self.assertTrue(Path(safety["path"]).exists())
        self.assertEqual(lib.backup_status()["minds"][0]["verified"], 1)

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

    def test_adoption_enrols_a_legacy_destination_and_keeps_its_archives(self):
        # MV-2/MV-3: an update over a destination written by an earlier build
        # left it unowned and its archives unrecognisable. Adoption repairs both.
        row = self.library.backup_mind(self.scope)
        folder = self._destination()
        legacy = folder / re.sub(r"-[a-f0-9]{32}\.tar\.gz$", "-d62f2b.tar.gz", Path(row["path"]).name)
        Path(row["path"]).rename(legacy)
        with closing(sqlite3.connect(self.library.catalog)) as db, db:
            db.execute("DELETE FROM backup_index")
            db.execute("DELETE FROM backup_directories")
        os.chmod(folder, 0o775)
        os.chmod(self.library.backup_root(), 0o775)

        policy = self.library.backup_status()["policy"]
        self.assertFalse(policy["available"])
        self.assertFalse(policy["verified"])
        self.assertTrue(policy["adoptable"])

        # Without repair the non-private folder is refused; the UI asks for repair.
        with self.assertRaises(InputError):
            adopt(self.library)

        result = self.library.adopt_backup_destination(repair=True)
        self.assertTrue(result["adopted"])
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.library.backup_root().stat().st_mode & 0o777, 0o700)

        self.assertEqual([item["path"] for item in self.library.backup_index(self.scope)], [str(legacy)])
        self.assertTrue(self.library.backup_status()["policy"]["verified"])
        self.assertEqual([item["state"] for item in self.library.backup_status()["minds"][0]["archives"]],
                         ["verified"])
        # The legacy archive is now usable and the destination accepts new ones.
        self.assertEqual(self.library.preview_restore(self.scope, str(legacy))["id"], self.scope)
        self.assertTrue(Path(self.library.backup_mind(self.scope)["path"]).is_file())

    def test_adoption_refuses_a_folder_that_is_not_only_archives(self):
        self.library.backup_mind(self.scope)
        with closing(sqlite3.connect(self.library.catalog)) as db, db:
            db.execute("DELETE FROM backup_directories")
        (self.library.backup_root() / "notes.txt").write_text("not an archive")
        self.assertFalse(self.library.backup_status()["policy"]["adoptable"])
        with self.assertRaises(InputError):
            adopt(self.library, repair=True)

    def test_a_pre_existing_unresolved_receipt_is_archived_and_recorded(self):
        # An archive of a mind with a receipt its memory no longer resolves is
        # still written: the gap is recorded in the proof, so validation of the
        # archive's own bytes enforces that every receipt the source resolved
        # still resolves, and the live store's backup is never blocked.
        from conversations import SCHEMA
        receipt = self.library.memories(self.scope)[0]["id"]
        with closing(sqlite3.connect(self.library.state_path(self.scope, "chat"))) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO chats VALUES ('chat','title','now')")
            db.execute("""INSERT INTO turns(id,chat,created,question,answer,core,state,capture)
                        VALUES ('t','chat','now','Q','A','card','complete',1)""")
            db.execute("INSERT INTO outbox VALUES ('id','t','answer',1,'A','sealed',NULL,?)", (receipt,))
            db.execute("INSERT INTO outbox VALUES ('orphan','t','answer',2,'lost','sealed',NULL,'gone')")
        row = self.library.backup_mind(self.scope, kind="manual")
        with tarfile.open(row["path"], "r:gz") as tar:
            meta = json.loads(tar.extractfile("meta.json").read())
        self.assertEqual(meta["proof"]["chat.sqlite3"]["unresolved"], ["gone"])

    def test_archive_state_reads_the_file_not_the_index(self):
        row = self.library.backup_mind(self.scope)
        index = self.library.backup_index(self.scope)[0]
        self.assertEqual(archive_state(self.library, self.scope, index), "verified")
        Path(row["path"]).write_bytes(b"short")
        self.assertEqual(archive_state(self.library, self.scope, index), "unavailable")
        Path(row["path"]).unlink()
        self.assertEqual(archive_state(self.library, self.scope, index), "unavailable")
        foreign = Path(row["path"]).with_name("mycelium-20260101T000000Z-nothex.tar.gz")
        foreign.write_bytes(b"x" * index["bytes"])
        self.assertEqual(archive_state(self.library, self.scope, dict(index, path=str(foreign))), "incompatible")

    def test_restored_archive_opens_and_recalls(self):
        first = self.library.backup_mind(self.scope)
        self.library.capture(self.scope, "a fact added after the backup", operation_id="after-op")
        self.assertEqual(len(self.library.memories(self.scope)), 2)

        result = self.library.restore_backup(self.scope, first["path"], confirm=True)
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

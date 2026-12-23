"""Store migration: the dry-run plan, the journalled switch and its resumption.

Acceptance 4 — a disposable copy keeps the memory/edge counts, the recall
results and the capture semantics; the registry resolves the new path; `chat-*`
stays at the data root and still binds.

Acceptance 5 — simulated exceptions and real process termination.
"""
from contextlib import closing
from pathlib import Path
import os
import errno
from unittest.mock import patch
import subprocess
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import sqlite3
import tempfile
import threading
import unittest

from memories import InputError, Library, MIGRATION_WRITERS

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class _Interrupted(Library):
    """Break one migration step, as a power loss between steps would."""

    break_at = None

    def _migration_checkpoint(self, step):
        if step == self.break_at:
            if step == "validate":
                raise InputError("the copy did not validate")
            raise KeyboardInterrupt(step)


class StorageMigrationTest(unittest.TestCase):
    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "data"
        self.mycelium = Path(self._tmp.name) / "mycelium"
        # The mind starts flat (`M == D`); `M` is configured afterwards.
        self.library = Library(self.root, SOURCE)
        self.scope = self.library.start_personal_ai("Alpha")["id"]
        self.library.capture(self.scope, "the first remembered fact", operation_id="migrate-op-1")
        self.library.capture(self.scope, "the second remembered fact", operation_id="migrate-op-2")
        from conversations import SCHEMA
        with closing(sqlite3.connect(self.library.state_path(self.scope, "chat"))) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO chats VALUES ('chat','title','now')")
            db.execute("""INSERT INTO turns(id,chat,created,question,answer,core,state,capture)
                        VALUES ('t','chat','now','Q','A','card','complete',1)""")
            receipt = self.library.memories(self.scope)[0]["id"]
            db.execute("INSERT INTO outbox VALUES ('id','t','answer',1,'A','sealed',NULL,?)", (receipt,))
        self.library.set_mycelium_root(str(self.mycelium))

    def tearDown(self):
        self._tmp.cleanup()

    def _reopen(self):
        """A fresh Library, as if the process had restarted."""
        return Library(self.root, SOURCE)

    def _broken(self, step):
        broken = _Interrupted(self.root, SOURCE)
        broken.break_at = step
        return broken

    @staticmethod
    def _counts(path):
        with closing(sqlite3.connect(path)) as db:
            return (db.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
                    db.execute("SELECT COUNT(*) FROM links").fetchone()[0])

    def test_plan_is_a_dry_run_and_migration_preserves_the_mind(self):
        legacy = self.root / f"{self.scope}.sqlite3"
        before = self._counts(legacy)
        plan = self.library.migration_plan(self.scope)
        self.assertTrue(plan["dryRun"])
        self.assertEqual(plan["source"], str(legacy))
        self.assertEqual(plan["target"], str(self.mycelium / "alpha" / "store.sqlite3"))
        self.assertFalse(plan["conflict"])
        self.assertTrue(plan["sufficient"])
        self.assertIsNone(plan["journal"])
        self.assertEqual(plan["writers"], list(MIGRATION_WRITERS))
        # The dry run wrote no state and moved nothing.
        self.assertEqual(self.library.journal(self.scope), [])
        self.assertEqual(self.library.layout(self.scope), "legacy")
        self.assertTrue(legacy.is_file())

        recalled = [entry["text"] for entry in self.library.memories(self.scope)]
        result = self.library.migrate_mind(self.scope, confirm=True)
        self.assertEqual(result["layout"], "manifest")
        self.assertEqual(result["journal"]["state"], "done")
        self.assertEqual(self.library.layout(self.scope), "manifest")
        target = self.mycelium / "alpha" / "store.sqlite3"
        self.assertEqual(self.library.store_path(self.scope), target)
        self.assertEqual(self._counts(target), before)
        self.assertEqual([entry["text"] for entry in self.library.memories(self.scope)], recalled)

        # Capture semantics are retained and land in the new store.
        self.library.capture(self.scope, "a third remembered fact", operation_id="migrate-op-3")
        self.assertEqual(self._counts(target)[0], before[0] + 1)

        # The legacy file is archived, never deleted, and recorded.
        archives = [row for row in self.library.backup_index(self.scope)
                    if row["kind"] == "migration-archive"]
        self.assertEqual(len(archives), 1)
        self.assertEqual(Path(archives[0]["path"]).parent, self.mycelium / "alpha" / "archive")
        self.assertTrue(Path(archives[0]["path"]).is_file())
        self.assertTrue(legacy.exists())

        # Conversation state stays at the data root and still binds.
        chat = self.library.state_path(self.scope, "chat")
        self.assertEqual(chat, self.root / f"chat-{self.scope}.sqlite3")
        self.assertTrue(chat.is_file())

        manifest = self.library.read_manifest(self.mycelium / "alpha" / "manifest.json")
        self.assertEqual(manifest["id"], self.scope)
        self.assertEqual(manifest["origin"]["kind"], "migrated")
        self.assertEqual(manifest["store"]["path"], "store.sqlite3")

        # A second migration of the same mind is refused.
        with self.assertRaises(InputError):
            self.library.migrate_mind(self.scope, confirm=True)

    def test_migration_requires_confirmation(self):
        with self.assertRaises(InputError):
            self.library.migrate_mind(self.scope)
        self.assertEqual(self.library.layout(self.scope), "legacy")
        self.assertEqual(self.library.journal(self.scope), [])

    def test_power_loss_during_the_copy_leaves_the_source_untouched(self):
        legacy = self.root / f"{self.scope}.sqlite3"
        before = self._counts(legacy)
        broken = self._broken("copy")
        with self.assertRaises(KeyboardInterrupt):
            broken.migrate_mind(self.scope, confirm=True)
        self.assertEqual(broken.journal(self.scope, "migrate")[0]["state"], "copy")
        self.assertEqual(broken.layout(self.scope), "legacy")
        self.assertTrue(legacy.is_file())
        self.assertEqual(self._counts(legacy), before)
        # A fresh process resumes and completes.
        resumed = self._reopen()
        self.assertTrue(resumed.migration_plan(self.scope)["resuming"])
        self.assertEqual(resumed.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")
        self.assertEqual(resumed.layout(self.scope), "manifest")
        self.assertEqual(self._counts(resumed.store_path(self.scope)), before)

    def test_failed_validation_keeps_the_source_and_marks_the_target_invalid(self):
        legacy = self.root / f"{self.scope}.sqlite3"
        before = self._counts(legacy)
        broken = self._broken("validate")
        with self.assertRaises(InputError):
            broken.migrate_mind(self.scope, confirm=True)
        self.assertEqual(broken.journal(self.scope, "migrate")[0]["state"], "invalid")
        self.assertEqual(broken.layout(self.scope), "legacy")
        self.assertTrue(legacy.is_file())
        self.assertEqual(self._counts(legacy), before)
        # The target is kept for diagnosis.
        self.assertEqual(len(list(self.mycelium.glob(".migration-*/store.sqlite3"))), 1)
        resumed = self._reopen()
        self.assertEqual(resumed.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")

    def test_interruption_after_the_manifest_keeps_the_registry_legacy(self):
        legacy = self.root / f"{self.scope}.sqlite3"
        broken = self._broken("published")
        with self.assertRaises(KeyboardInterrupt):
            broken.migrate_mind(self.scope, confirm=True)
        self.assertEqual(broken.journal(self.scope, "migrate")[0]["state"], "manifest")
        self.assertEqual(broken.layout(self.scope), "legacy")
        self.assertTrue(legacy.is_file())
        # The manifest is on disk but the registry has not switched, so a fresh
        # process still resolves the legacy path: the target stays unverified.
        resumed = self._reopen()
        self.assertEqual(resumed.layout(self.scope), "legacy")
        self.assertEqual(resumed.store_path(self.scope), legacy)
        self.assertTrue(resumed.migration_plan(self.scope)["resuming"])
        self.assertEqual(resumed.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")
        self.assertEqual(resumed.layout(self.scope), "manifest")

    def test_interruption_before_the_archive_works_from_the_mycelium_root(self):
        legacy = self.root / f"{self.scope}.sqlite3"
        broken = self._broken("archive")
        with self.assertRaises(KeyboardInterrupt):
            broken.migrate_mind(self.scope, confirm=True)
        self.assertEqual(broken.journal(self.scope, "migrate")[0]["state"], "switched")
        target = self.mycelium / "alpha" / "store.sqlite3"
        self.assertEqual(broken.layout(self.scope), "manifest")
        self.assertEqual(broken.store_path(self.scope), target)
        # No write until both activation and archival have durable proof.
        with self.assertRaises(InputError):
            broken.capture(self.scope, "written after the switch", operation_id="post-switch")
        self.assertEqual(self._counts(target)[0], 2)
        self.assertEqual(self._counts(legacy)[0], 2)
        # A fresh process reports the legacy file as a leftover, then archives it.
        resumed = self._reopen()
        leftovers = {row["id"]: row["leftover"] for row in resumed.storage_minds()}
        self.assertEqual(leftovers[self.scope], str(legacy))
        self.assertEqual(resumed.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")
        self.assertTrue(legacy.exists())
        status = next(row for row in resumed.storage_minds() if row["id"] == self.scope)
        self.assertIsNone(status["leftover"])
        self.assertEqual(status["retiredSource"], str(legacy))
        resumed.capture(self.scope, "written after the switch", operation_id="post-switch")
        self.assertEqual(self._counts(target)[0], 3)

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires process kill")
    def test_real_process_death(self):
        child = """
import os, signal, sys
from pathlib import Path
from memories import Library
class Crash(Library):
    def _migration_checkpoint(self, step):
        if step == sys.argv[2]:
            os.kill(os.getpid(), signal.SIGKILL)
root = Path(sys.argv[1])
lib = Crash(root / 'data', Path(sys.argv[3]))
scope = lib.start_personal_ai('Child')['id']
lib.capture(scope, 'committed before termination', operation_id='first')
lib.set_mycelium_root(str(root / 'm'))
lib.migrate_mind(scope, confirm=True)
"""
        for step in ("copy", "archive-copy", "manifest", "published", "switching", "switched",
                     "archive", "renamed", "index"):
            with self.subTest(step=step):
                base = self.root.parent / step
                result = subprocess.run([sys.executable, "-B", "-c", child, base, step, SOURCE],
                                        cwd=self.root.parent, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                                        timeout=60)
                self.assertEqual(result.returncode, -signal.SIGKILL)
                lib = Library(base / "data", SOURCE)
                scope = lib.personal_ai()["id"]
                self.assertEqual(lib.backup_index(scope), [])
                with self.assertRaises(InputError):
                    lib.capture(scope, "unsafe write")
                outcome = lib.migrate_mind(scope, confirm=True)
                self.assertEqual(outcome["journal"]["state"], "done")
                self.assertEqual(len(lib.backup_index(scope)), 1)
                self.assertEqual(lib.memories(scope)[0]["text"], "committed before termination")
                self.assertEqual(self._counts(Path(outcome["archive"]))[0], 1)

    def test_intervening_native_capture_rebuilds_published_generation(self):
        with self.assertRaises(KeyboardInterrupt):
            self._broken("published").migrate_mind(self.scope, confirm=True)
        source = self.library.store_path(self.scope)
        with closing(self.library.store_type(source)) as store:
            store.teach_cell("extra", "intervening capture", "extra", None, "legacy")
        result = self._reopen().migrate_mind(self.scope, confirm=True)
        self.assertEqual(self._counts(Path(result["archive"]))[0], 3)
        self.assertIn("intervening capture", [r["text"] for r in self.library.memories(self.scope)])

    def test_wal_and_associations_and_provenance_survive_in_independent_archive(self):
        scope = self.scope
        source = self.library.store_path(scope)
        with closing(sqlite3.connect(source)) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            reader.execute("BEGIN")
            ids = sorted(r[0] for r in reader.execute("SELECT id FROM memories"))
            last = self.library.capture(scope, "only in WAL", provenance={"scopeId": scope, "turnId": "t"})
            with closing(sqlite3.connect(source)) as db, db:
                db.execute(self.library.associations.SCHEMA[0])
                db.execute("INSERT INTO associations VALUES (?,?,2,1,4,'then','now')", ids)
            self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 2)
            result = self.library.migrate_mind(scope, confirm=True)
            for key in ("target", "archive"):
                with closing(sqlite3.connect(Path(result[key]).as_uri()+"?immutable=1", uri=True)) as db:
                    self.assertEqual(db.execute("SELECT used,confirmed FROM associations").fetchone(), (2, 1))
                    self.assertEqual(db.execute("SELECT id FROM memory_provenance").fetchone()[0], last["id"])
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 3)
            self.assertTrue(self.library.backup_index(scope)[0]["verified"])
            self.assertEqual(self.library.backup_status()["minds"][0]["verified"], 0)

    def test_foreign_destination_writes_freeze_even_after_restart(self):
        with self.assertRaises(KeyboardInterrupt):
            self._broken("switched").migrate_mind(self.scope, confirm=True)
        target = self.library.store_path(self.scope)
        with closing(sqlite3.connect(target)) as db, db:
            db.execute("UPDATE memories SET source='unexpected'")
        for lib in (self.library, self._reopen()):
            with self.assertRaisesRegex(InputError, "diverged"):
                lib.migrate_mind(self.scope, confirm=True)
            with self.assertRaises(InputError):
                lib.capture(self.scope, "forbidden")
        self.assertEqual(self._counts(target)[0], 2)

    def test_late_retired_writer_freezes_access(self):
        source = self.library.store_path(self.scope)
        self.library.migrate_mind(self.scope, confirm=True)
        self.library.capture(self.scope, "legitimate")
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE memories SET source='late'")
        for lib in (self.library, self._reopen()):
            with self.assertRaisesRegex(InputError, "diverged"):
                lib.capture(self.scope, "blocked")

    def test_turn_in_flight_then_queued_receipt_resumes(self):
        from conversations import Conversations
        chat = self.library.state_path(self.scope, "chat")
        with closing(sqlite3.connect(chat)) as db, db:
            db.execute("UPDATE turns SET state='running'")
        with self.assertRaisesRegex(InputError, "active turns"):
            self.library.migrate_mind(self.scope, confirm=True)
        with closing(sqlite3.connect(chat)) as db, db:
            db.execute("UPDATE turns SET state='complete'")
            db.execute("INSERT INTO outbox VALUES ('queued','t','answer',2,'pending fact','queued',NULL,NULL)")
        self.library.migrate_mind(self.scope, confirm=True)
        conversations = Conversations(self._reopen(), self.root)
        try:
            for _ in range(100):
                with conversations.db(self.scope) as db:
                    rows = db.execute("SELECT state,receipt FROM outbox ORDER BY id").fetchall()
                if rows[1][0] == "sealed":
                    break
                time.sleep(.05)
            self.assertEqual([row[0] for row in rows], ["sealed", "sealed"])
            self.assertTrue({row[1] for row in rows} <= {r["id"] for r in self.library.memories(self.scope)})
        finally:
            conversations.close()

    def test_simultaneous_requests_and_queued_writer(self):
        lib = self._reopen()
        blocked, release = threading.Event(), threading.Event()
        def pause(step):
            if step == "switched":
                blocked.set()
                release.wait(10)
        self.library._migration_checkpoint = pause
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(self.library.migrate_mind, self.scope, confirm=True)
            self.assertTrue(blocked.wait(10))
            second = pool.submit(lib.migrate_mind, self.scope, confirm=True)
            capture = pool.submit(lib.capture, self.scope, "lands on destination")
            release.set()
            outcome = first.result(timeout=10)
            with self.assertRaises(InputError):
                second.result(timeout=10)
            capture.result(timeout=10)
        self.assertEqual(self._counts(Path(outcome["source"]))[0], 2)
        self.assertEqual(self._counts(Path(outcome["target"]))[0], 3)
        self.assertEqual(len(lib.backup_index(self.scope)), 1)

    def test_activation_failure_is_a_durable_write_fence(self):
        lib = self._reopen()
        with patch.object(lib, "open", side_effect=InputError("reopen failed")):
            with self.assertRaisesRegex(InputError, "reopen failed"):
                lib.migrate_mind(self.scope, confirm=True)
        fresh = self._reopen()
        self.assertEqual(fresh.layout(self.scope), "manifest")
        self.assertEqual(fresh.journal(self.scope)[0]["state"], "switched")
        with self.assertRaises(InputError):
            fresh.capture(self.scope, "premature")
        self.assertEqual(fresh.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")

    def test_corrupt_published_archive_is_never_indexed_or_replaced(self):
        with self.assertRaises(KeyboardInterrupt):
            self._broken("renamed").migrate_mind(self.scope, confirm=True)
        archive = Path(self.library.migration_plan(self.scope)["archive"])
        archive.write_bytes(b"corrupt")
        with self.assertRaises(InputError):
            self._reopen().migrate_mind(self.scope, confirm=True)
        self.assertEqual(archive.read_bytes(), b"corrupt")
        self.assertEqual(self.library.backup_index(self.scope), [])
        with self.assertRaises(InputError):
            self.library.capture(self.scope, "premature")

    def test_failed_archive_write_restarts_in_fresh_directory(self):
        def fault(step):
            if step == "archive-copy":
                raise OSError(errno.ENOSPC, "No space")
        self.library._migration_checkpoint = fault
        with self.assertRaises(OSError):
            self.library.migrate_mind(self.scope, confirm=True)
        self.assertEqual(self.library.layout(self.scope), "legacy")
        self.assertEqual(self.library.journal(self.scope)[0]["state"], "invalid")
        # A cross-root rename would raise EXDEV. Both actual renames stay in M.
        rename = os.rename
        def same_device(a, b):
            if Path(a).is_relative_to(self.mycelium) != Path(b).is_relative_to(self.mycelium):
                raise OSError(errno.EXDEV, "cross-volume")
            return rename(a, b)
        with patch("os.rename", same_device):
            self._reopen().migrate_mind(self.scope, confirm=True)
        self.assertEqual(len(list(self.mycelium.glob(".migration-*"))), 1)

    def test_unsupported_schema_is_refused_before_copy(self):
        with closing(sqlite3.connect(self.library.store_path(self.scope))) as db:
            db.execute("PRAGMA user_version=42")
            with self.assertRaisesRegex(InputError, "schema version"):
                self.library.migrate_mind(self.scope, confirm=True)
            db.execute("PRAGMA user_version=0")
        self.assertEqual(self.library.journal(), [])

    def test_migration_preserves_a_pre_existing_unresolved_receipt(self):
        # Operator bench maintenance removes captures older turns still
        # reference. That gap is pre-existing data, so the relocation carries it
        # across instead of refusing, while the memory the source resolved still
        # resolves in the destination.
        receipt = self.library.memories(self.scope)[0]["id"]
        with closing(sqlite3.connect(self.library.state_path(self.scope, "chat"))) as db, db:
            db.execute("INSERT INTO outbox VALUES ('orphan','t','answer',2,'lost fact','sealed',NULL,'gone')")
        self.library.migrate_mind(self.scope, confirm=True)
        target = self.library.store_path(self.scope)
        self.assertEqual(target, self.mycelium / "alpha" / "store.sqlite3")
        with closing(sqlite3.connect(target)) as db:
            self.assertTrue(db.execute("SELECT 1 FROM memories WHERE id=?", (receipt,)).fetchone())
        with closing(sqlite3.connect(self.library.state_path(self.scope, "chat"))) as db:
            self.assertEqual(dict(db.execute("SELECT id,receipt FROM outbox WHERE state='sealed'")),
                             {"id": receipt, "orphan": "gone"})
        detail = self.library.journal(self.scope)[0]["detail"]
        self.assertEqual(detail["history"]["chat_unresolved"], ["gone"])

    def test_a_receipt_that_resolved_before_the_copy_must_still_resolve(self):
        # The store verification already refuses a copy that lost a memory, so
        # this asserts the receipt-specific gate itself: preserving the source's
        # unresolved set is the only tolerated difference.
        from storage_migration import require_receipts_preserved, unresolved_receipts
        receipt = self.library.memories(self.scope)[0]["id"]
        source = self.root / f"{self.scope}.sqlite3"
        copied = Path(self._tmp.name) / "copied.sqlite3"
        with closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(copied)) as target:
            origin.backup(target)
            target.execute("DELETE FROM memories WHERE id=?", (receipt,))
            target.commit()
        with closing(sqlite3.connect(self.library.state_path(self.scope, "chat"))) as chat, \
                closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(copied)) as damaged:
            self.assertEqual(unresolved_receipts(chat, origin), [])
            require_receipts_preserved(chat, origin, ())
            self.assertEqual(unresolved_receipts(chat, damaged), [receipt])
            with self.assertRaisesRegex(InputError, "no longer resolves"):
                require_receipts_preserved(chat, damaged, ())

    def test_replaced_target_is_never_adopted(self):
        with self.assertRaises(KeyboardInterrupt):
            self._broken("published").migrate_mind(self.scope, confirm=True)
        target = Path(self.library.migration_plan(self.scope)["target"])
        target.rename(target.with_suffix(".old"))
        target.write_bytes(target.with_suffix(".old").read_bytes())
        with self.assertRaises(InputError):
            self._reopen().migrate_mind(self.scope, confirm=True)
        self.assertEqual(self.library.layout(self.scope), "legacy")
        self.assertEqual(self._counts(target)[0], 2)

    def test_raw_sqlite_writer_cannot_commit_during_copy(self):
        source = self.library.store_path(self.scope)
        attempts = []
        def try_write(step):
            if step == "manifest":
                with closing(sqlite3.connect(source, timeout=0)) as db:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        db.execute("UPDATE memories SET source='late'")
                    attempts.append(step)
        self.library._migration_checkpoint = try_write
        self.library.migrate_mind(self.scope, confirm=True)
        self.assertEqual(attempts, ["manifest"])

    def test_capture_and_sealed_receipt_are_one_gate_interval(self):
        from conversations import Conversations
        chat = self.library.state_path(self.scope, "chat")
        with closing(sqlite3.connect(chat)) as db, db:
            db.execute("INSERT INTO outbox VALUES ('new','t','answer',2,'between','queued',NULL,NULL)")
        committed, release = threading.Event(), threading.Event()
        capture = self.library.capture

        def pause(*args, **kwargs):
            record = capture(*args, **kwargs)
            committed.set()
            release.wait(10)
            return record

        self.library.capture = pause
        other = self._reopen()
        worker = Conversations(self.library, self.root)
        try:
            self.assertTrue(committed.wait(10))
            with ThreadPoolExecutor(1) as pool:
                migration = pool.submit(other.migrate_mind, self.scope, confirm=True)
                try:
                    with self.assertRaises(TimeoutError):
                        migration.result(timeout=.2)
                    self.assertEqual(other.journal(self.scope), [])
                finally:
                    release.set()
                result = migration.result(timeout=10)
            with closing(sqlite3.connect(chat)) as db:
                self.assertEqual(db.execute("SELECT state FROM outbox WHERE id='new'").fetchone()[0], "sealed")
            self.assertEqual(self._counts(Path(result["archive"]))[0], 3)
        finally:
            release.set()
            worker.close()

    def test_catalog_journal_disagreement_cannot_fall_back_or_complete(self):
        with self.assertRaises(KeyboardInterrupt):
            self._broken("switched").migrate_mind(self.scope, confirm=True)
        with closing(self.library._catalog_db()) as db, db:
            db.execute("UPDATE storage_journal SET state='manifest'")
        lib = self._reopen()
        with self.assertRaises(InputError):
            lib.migrate_mind(self.scope, confirm=True)
        with self.assertRaises(InputError):
            lib.capture(self.scope, "unsafe write")
        self.assertEqual(lib.backup_index(self.scope), [])

    def test_migration_waits_for_a_writer_in_flight(self):
        # The barrier is a real lock, not a filesystem convention: a writer
        # holding the read side keeps the migration from starting.
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors = []

        def writer():
            with self.library.open(self.scope):
                started.set()
                release.wait(5)

        def migrate():
            try:
                self.library.migrate_mind(self.scope, confirm=True)
            except BaseException as error:  # pragma: no cover - the assertion reports it
                errors.append(error)
            finally:
                finished.set()

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        migrator = threading.Thread(target=migrate, daemon=True)
        migrator.start()
        self.assertFalse(finished.wait(0.2))
        release.set()
        thread.join(5)
        migrator.join(5)
        self.assertEqual(errors, [])
        self.assertTrue(finished.is_set())
        self.assertEqual(self.library.layout(self.scope), "manifest")


if __name__ == "__main__":
    unittest.main()

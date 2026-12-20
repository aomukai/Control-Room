"""Store migration: the dry-run plan, the journalled switch and its resumption.

Acceptance 4 — a disposable copy keeps the memory/edge counts, the recall
results and the capture semantics; the registry resolves the new path; `chat-*`
stays at the data root and still binds.

Acceptance 5 — each row of the §6 interruption matrix, resumed after a
simulated power loss. A killed process is simulated by raising from the step
under test and then opening a fresh `Library`, the way the backup suite
simulates a torn archive.
"""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile
import threading
import unittest

from memories import InputError, Library, MIGRATION_WRITERS

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class _Interrupted(Library):
    """Break one migration step, as a power loss between steps would."""

    break_at = None

    def _migration_copy(self, source, target):
        if self.break_at == "copy":
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_bytes(b"partial copy")
            raise KeyboardInterrupt("power loss during the copy")
        return super()._migration_copy(source, target)

    def _migration_validate(self, source, target):
        if self.break_at == "validate":
            raise InputError("the copy did not validate")
        return super()._migration_validate(source, target)

    def _migration_switch(self, scope, slug, fingerprint):
        if self.break_at == "switch":
            raise KeyboardInterrupt("power loss after the manifest")
        return super()._migration_switch(scope, slug, fingerprint)

    def _migration_archive(self, scope, source, directory):
        if self.break_at == "archive":
            raise KeyboardInterrupt("power loss before the archive")
        return super()._migration_archive(scope, source, directory)


@unittest.skip("Migration activation suspended until phase 2. Keep the original recovery cases for requalification.")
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
        (self.root / f"chat-{self.scope}.sqlite3").write_bytes(b"conversation state")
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
        self.assertFalse(legacy.exists())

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
        self.assertTrue((self.mycelium / "alpha" / "store.sqlite3").is_file())
        resumed = self._reopen()
        self.assertEqual(resumed.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")

    def test_interruption_after_the_manifest_keeps_the_registry_legacy(self):
        legacy = self.root / f"{self.scope}.sqlite3"
        broken = self._broken("switch")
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
        # The mind works from `M` and never falls back to the source.
        broken.capture(self.scope, "written after the switch", operation_id="post-switch")
        self.assertEqual(self._counts(target)[0], 3)
        self.assertEqual(self._counts(legacy)[0], 2)
        # A fresh process reports the legacy file as a leftover, then archives it.
        resumed = self._reopen()
        leftovers = {row["id"]: row["leftover"] for row in resumed.storage_minds()}
        self.assertEqual(leftovers[self.scope], str(legacy))
        self.assertEqual(resumed.migrate_mind(self.scope, confirm=True)["journal"]["state"], "done")
        self.assertFalse(legacy.exists())
        self.assertIsNone({row["id"]: row["leftover"] for row in resumed.storage_minds()}[self.scope])
        self.assertEqual(self._counts(target)[0], 3)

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

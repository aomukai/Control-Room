"""Relocating a manifest mind into a new independent Mycelium root.

Relocation copies a verified snapshot into the new root, publishes it in place,
then switches the settings root and every binding in one catalog transaction.
The source directory is never rewritten, so an interrupted attempt is discarded
rather than rolled back, and the whole operation is refused when the destination
is the data directory, a foreign nonempty folder, or a diverged copy.

Uses disposable stores only; `CONTROL_ROOM_MYCELIUM_SOURCE` must point at the
current Mycelium checkout.
"""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile
import unittest

from memories import InputError, Library, file_digest
from storage_migration import relocate, relocate_finish

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


class _Interrupted(Library):
    """Break one relocation step, as a power loss between steps would."""

    break_at = None

    def _migration_checkpoint(self, step):
        if step == self.break_at:
            raise KeyboardInterrupt(step)


@unittest.skipUnless((SOURCE / "mycelium" / "store.py").is_file(), "requires Mycelium")
class StorageRelocation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "data"
        self.mycelium = self.base / "minds"
        self.library = Library(self.root, SOURCE)
        self.scope = self.library.start_personal_ai("Alpha")["id"]
        self.library.capture(self.scope, "the first remembered fact", operation_id="relocate-op-1")
        # Configure an independent root, then migrate the flat store into it, so
        # the mind is a manifest directory this test can relocate.
        self.library.set_mycelium_root(str(self.mycelium))
        self.library.migrate_mind(self.scope, confirm=True)
        self.slug = next(row["slug"] for row in self.library.storage_minds() if row["id"] == self.scope)

    def _reopen(self):
        return Library(self.root, SOURCE)

    def source_directory(self):
        return self.mycelium / self.slug

    def test_relocation_copies_and_retains_the_source(self):
        target = self.base / "new"
        source = self.source_directory()
        digest = file_digest(source / "store.sqlite3")
        identity = self.library.identity(self.scope)
        report = self.library.set_mycelium_root(str(target))
        self.assertTrue(report["changed"])
        self.assertEqual(report["mindsToRelocate"], [self.scope])
        self.assertEqual(self.library.layout(self.scope), "manifest")
        self.assertEqual(self.library.mycelium_root, target)
        self.assertEqual(self.library.store_path(self.scope).parent.parent, target)
        reopened = self._reopen()
        self.assertEqual(reopened.mycelium_root, target)
        self.assertEqual(reopened.layout(self.scope), "manifest")
        self.assertEqual(reopened.store_path(self.scope), target / self.slug / "store.sqlite3")
        self.assertEqual(reopened.identity(self.scope), identity)
        self.assertEqual([item["text"] for item in reopened.memories(self.scope)],
                         ["the first remembered fact"])
        # The source directory is retained, byte-for-byte, with its manifest.
        self.assertTrue((source / "manifest.json").is_file())
        self.assertEqual(file_digest(source / "store.sqlite3"), digest)
        self.assertEqual(reopened._journal_row(self.scope, "relocate")["state"], "done")

    def test_dry_run_previews_and_writes_nothing(self):
        target = self.base / "preview"
        report = self.library.set_mycelium_root(str(target), dry_run=True)
        self.assertFalse(report["changed"])
        self.assertTrue(report["dryRun"])
        self.assertEqual(report["mindsToRelocate"], [self.scope])
        self.assertFalse(target.exists())
        self.assertEqual(self.library.mycelium_root, self.mycelium)
        self.assertIsNone(self.library._journal_row(self.scope, "relocate"))

    def test_refuses_the_data_directory_and_a_nonempty_foreign_root(self):
        with self.assertRaisesRegex(InputError, "cannot be relocated into the data directory"):
            self.library.set_mycelium_root(str(self.root))
        occupied = self.base / "occupied"
        occupied.mkdir(mode=0o700)
        os.chmod(occupied, 0o700)
        (occupied / "stray.txt").write_text("not ours", encoding="utf-8")
        with self.assertRaisesRegex(InputError, "Nonempty folder"):
            self.library.set_mycelium_root(str(occupied))
        self.assertEqual(self.library.mycelium_root, self.mycelium)
        self.assertEqual(self.library.layout(self.scope), "manifest")

    def test_a_fault_after_publication_is_discarded_not_resumed(self):
        target = self.base / "new"
        source = self.source_directory()
        digest = file_digest(source / "store.sqlite3")
        broken = _Interrupted(self.root, SOURCE)
        broken.break_at = "relocation-published"
        with self.assertRaises(KeyboardInterrupt):
            broken.set_mycelium_root(str(target))
        self.assertEqual(broken.mycelium_root, self.mycelium)
        reopened = self._reopen()
        self.assertEqual(reopened.mycelium_root, self.mycelium)
        self.assertEqual(reopened.layout(self.scope), "manifest")
        self.assertEqual(reopened._journal_row(self.scope, "relocate")["state"], "published")
        with self.assertRaisesRegex(InputError, "incomplete storage operation"):
            reopened.require_volume(self.scope)
        with self.assertRaisesRegex(InputError, "discarded, not resumed"):
            reopened.recover_migration(self.scope, action="resume")
        report = reopened.recover_migration(self.scope, action="abandon")
        self.assertEqual(report["action"], "abandoned")
        self.assertEqual(report["state"], "published")
        self.assertIsNone(report["journal"])
        self.assertEqual(list(target.glob(".relocation-*")), [])
        self.assertFalse((target / self.slug).exists())
        self.assertEqual(file_digest(source / "store.sqlite3"), digest)
        self.assertEqual(reopened.mycelium_root, self.mycelium)
        # A fresh relocation now succeeds and resolves the mind at the new root.
        again = self._reopen().set_mycelium_root(str(target))
        self.assertTrue(again["changed"])
        self.assertEqual(self._reopen().mycelium_root, target)
        self.assertEqual([item["text"] for item in self._reopen().memories(self.scope)],
                         ["the first remembered fact"])

    def test_a_diverged_copy_is_refused_and_discarded(self):
        target = self.base / "new"
        target.mkdir(mode=0o700)
        report = relocate(self.library, self.scope, target)
        stage = Path(report["staged"])
        with closing(sqlite3.connect(stage / "store.sqlite3")) as db, db:
            db.execute("UPDATE memories SET source='tampered'")
        with self.assertRaisesRegex(InputError, "diverged"):
            relocate_finish(self.library, self.scope, target)
        self.assertEqual(self.library._journal_row(self.scope, "relocate")["state"], "ready")
        self.assertEqual(self.library.mycelium_root, self.mycelium)
        discarded = self.library.recover_migration(self.scope, action="abandon")
        self.assertEqual(discarded["action"], "abandoned")
        self.assertIsNone(discarded["journal"])
        self.assertFalse(stage.exists())
        self.assertFalse((target / self.slug).exists())

    def test_a_legacy_only_installation_keeps_the_flat_store(self):
        root = self.base / "flat"
        library = Library(root, SOURCE)
        scope = library.start_personal_ai("Beta")["id"]
        library.capture(scope, "flat fact", operation_id="flat-op")
        target = self.base / "flat-minds"
        report = library.set_mycelium_root(str(target))
        self.assertTrue(report["changed"])
        self.assertEqual(report["mindsToRelocate"], [])
        self.assertEqual(library.mycelium_root, target)
        self.assertEqual(library.layout(scope), "legacy")
        self.assertEqual(library.store_path(scope), root / f"{scope}.sqlite3")
        self.assertTrue((root / f"{scope}.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()

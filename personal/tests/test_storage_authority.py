"""Behavioral qualification of the shared storage authority on disposable data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

from memories import CATALOG_ID, InputError, Library
from storage_authority import HostLease, reserve_mounts
from workspaces import Workspaces

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


@unittest.skipUnless((SOURCE / "mycelium/store.py").is_file(), "Requires development Mycelium")
class AuthorityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.data = self.base / "data"
        self.root = self.base / "minds"
        self.lib = Library(self.data, SOURCE, mycelium_root=self.root)
        self.scope = self.lib.start_personal_ai("Alpha")["id"]
        self.lib.capture(self.scope, "original alpha")
        self.path = self.lib.store_path(self.scope)
        self.manifest = self.lib.manifest_path(self.scope)

    def assert_blocked(self, library):
        with self.assertRaises(ValueError):
            library.capture(self.scope, "must never land")
        with self.assertRaises(ValueError):
            library.backup_mind(self.scope)
        self.assertFalse(library.storage_minds()[0]["available"])

    def test_root_swap_live_and_restart(self):
        self.root.rename(self.base / "original")
        self.root.mkdir(mode=0o700)
        for lib in (self.lib, Library(self.data, SOURCE)):
            self.assertFalse(lib.storage_status()["volume"]["ok"])
            self.assert_blocked(lib)
            with self.assertRaises(InputError):
                lib.add_mind("Replacement")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_manifest_tamper_missing_and_unknown_version(self):
        payload = self.manifest.read_bytes()
        self.manifest.rename(self.base / "saved")
        self.assert_blocked(self.lib)
        for key, value in (("version", 100), ("id", "b"*32), ("identity", {"id": "c"*32, "name": "Alpha"}),
                           ("origin", {"kind": "other"})):
            self.manifest.write_text(json.dumps({**json.loads(payload), key: value}))
            self.assert_blocked(self.lib)
        self.manifest.write_bytes(payload)
        self.assertEqual(self.lib.memories(self.scope)[0]["text"], "original alpha")

    def test_duplicate_identity_and_stale_layout(self):
        beta = self.lib.add_mind("Beta")
        with closing(sqlite3.connect(self.lib.catalog)) as db, db:
            db.execute("UPDATE identity_bindings SET identity=? WHERE scope=?", (beta["identity"]["id"], self.scope))
        self.assert_blocked(self.lib)
        with closing(sqlite3.connect(self.lib.catalog)) as db, db:
            db.execute("UPDATE mycelia SET layout='legacy', slug=NULL WHERE id=?", (self.scope,))
        self.assertEqual(self.lib.layout(self.scope), "legacy")
        self.assert_blocked(self.lib)
        self.assertFalse((self.data / f"{self.scope}.sqlite3").exists())

    def test_database_substitution_and_directory_substitution(self):
        saved = self.base / "original"
        self.path.rename(saved)
        self.assert_blocked(self.lib)
        self.assertFalse(self.path.exists())
        shutil.copyfile(saved, self.path)
        self.assert_blocked(Library(self.data, SOURCE))
        directory = self.path.parent
        directory.rename(self.base / "old")
        directory.mkdir(mode=0o700)
        saved.rename(self.path)
        shutil.copyfile(self.base / "old/manifest.json", self.manifest)
        self.assert_blocked(Library(self.data, SOURCE))

    def test_second_installation_can_only_preview(self):
        second = Library(self.base / "other", SOURCE, mycelium_root=self.root)
        self.assertEqual(second.discover_minds()[0]["id"], self.scope)
        self.assertIsNone(second.personal_ai())
        with self.assertRaises(InputError):
            second.add_mind("Foreign")
        self.assertEqual(second.registered_ids(), [])
        self.assertEqual(self.lib.memories(self.scope)[0]["text"], "original alpha")
        clone = self.base / "clone"
        shutil.copytree(self.data, clone)
        with self.assertRaisesRegex(InputError, "another installation"):
            Library(clone, SOURCE)

    def test_second_process_refused_before_catalog_changes(self):
        code = """from memories import Library
import sys
try:
    Library(sys.argv[1], sys.argv[2])
except ValueError as error:
    assert 'ownership' in str(error), error
else:
    raise AssertionError('duplicate lease')
"""
        subprocess.run([sys.executable, "-B", "-c", code, self.data, SOURCE],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=20)

    def test_waiting_opener_rechecks_active_identity_across_handles(self):
        other = Library(self.data, SOURCE)
        second = self.lib.add_mind("Beta")["id"]
        started = threading.Event()

        def capture():
            started.set()
            other.capture(self.scope, "stale write")

        with ThreadPoolExecutor() as pool:
            with self.lib.quiesce(self.scope):
                task = pool.submit(capture)
                self.assertTrue(started.wait(2))
                with self.assertRaises(TimeoutError):
                    task.result(timeout=.15)
                self.lib.switch_mind(second)
            with self.assertRaises(KeyError):
                task.result(timeout=3)
        self.assertEqual(self.lib.memories(second), [])
        self.lib.switch_mind(self.scope)
        self.assertEqual(len(self.lib.memories(self.scope)), 1)

    def test_backup_waits_for_writer_and_sees_wal_commit(self):
        other = Library(self.data, SOURCE)
        started = threading.Event()

        def backup():
            started.set()
            return other.backup_mind(self.scope)

        with ThreadPoolExecutor() as pool, closing(sqlite3.connect(self.path)) as reader:
            self.assertEqual(reader.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM memories").fetchone()
            with self.lib.open(self.scope):
                task = pool.submit(backup)
                self.assertTrue(started.wait(2))
                with self.assertRaises(TimeoutError):
                    task.result(timeout=.15)
                self.lib.capture(self.scope, "committed in WAL")
            import tarfile
            with tarfile.open(task.result(timeout=5)["path"]) as archive:
                self.assertEqual(json.load(archive.extractfile("meta.json"))["counts"]["memories"], 2)

    def test_workspace_protection_both_directions(self):
        project = self.base / "repo"
        project.mkdir()
        workspaces = Workspaces([project])
        self.lib.bind_workspaces(workspaces)
        for action in (lambda: self.lib.set_mycelium_root(str(project / "new"), dry_run=True),
                       lambda: self.lib.set_backup_policy(root=str(project / "new")),
                       lambda: workspaces.add(str(self.root)), lambda: workspaces.add(str(self.path.parent))):
            with self.assertRaises(InputError):
                action()
        self.assertFalse((project / "new").exists())
        parent = self.base / "external"
        parent.mkdir()
        dest = parent / "backups"
        self.lib.set_backup_policy(root=str(dest))
        for path in (parent, dest):
            with self.assertRaises(InputError):
                workspaces.add(str(path))

    def test_paused_operations_and_incomplete_journal(self):
        for action in (lambda: self.lib.restore_backup(self.scope, "missing"),
                       lambda: self.lib.prune_backups(self.scope)):
            with self.assertRaisesRegex(InputError, "disabled"):
                action()
        for state in ("copy", "invalid", "manifest", "switched"):
            self.lib._journal_write(self.scope, "migrate", state)
            self.assert_blocked(Library(self.data, SOURCE))
        self.assertTrue(self.path.is_file())

    def test_delete_anomaly_protects_the_active_mind_and_removes_a_leftover(self):
        with self.assertRaisesRegex(InputError, "active mind is protected"):
            self.lib.delete_anomaly(self.scope)
        self.assertTrue(self.path.is_file())
        orphan = "a" * 32
        leftover = self.root / f"{orphan}.sqlite3"
        shutil.copyfile(self.path, leftover)
        self.assertEqual(self.lib.delete_anomaly(orphan), {"id": orphan, "deleted": [str(leftover)]})
        self.assertFalse(leftover.exists())

    def test_one_host_per_lease_and_mounts_respect_protected_roots(self):
        lease = HostLease(self.data)
        try:
            with self.assertRaises(ValueError):
                HostLease(self.data)
        finally:
            lease.close()
        HostLease(self.data).close()
        self.lib.bind_workspaces(Workspaces([]))
        with self.assertRaises(InputError):
            reserve_mounts(self.data, [(str(self.root), "/toolchain", "rw")])
        project = self.base / "tools"
        project.mkdir()
        reserve_mounts(self.data, [(str(project), "/toolchain", "ro")])
        with self.assertRaises(InputError):
            self.lib.set_backup_policy(root=str(project / "archives"))

    def test_catalog_replacement_and_missing_catalog_fail_closed(self):
        saved = self.base / "old-catalog"
        self.lib.catalog.rename(saved)
        with self.assertRaises(OSError):
            self.lib.personal_ai()
        self.assertFalse(self.lib.catalog.exists())
        shutil.copyfile(saved, self.lib.catalog)
        with self.assertRaises(InputError):
            self.lib.capture(self.scope, "stale catalog")

    def test_legacy_backup_cannot_recreate_missing_external_root(self):
        lib = Library(self.base / "old-data", SOURCE)
        scope = lib.start_personal_ai("Existing")["id"]
        external = self.base / "external"
        lib.set_mycelium_root(str(external))
        external.rename(self.base / "unplugged")
        lib.capture(scope, "legacy works")
        with self.assertRaises(InputError):
            lib.backup_mind(scope)
        self.assertFalse(external.exists())

    def test_two_legacy_stores_adopt_only_selected(self):
        data = self.base / "legacy"
        data.mkdir(mode=0o700)
        scopes = ["1"*32, "2"*32]
        with closing(sqlite3.connect(data / "control-room.sqlite3")) as catalog, catalog:
            catalog.execute(f"PRAGMA application_id={CATALOG_ID}")
            catalog.execute("CREATE TABLE mycelia(id TEXT PRIMARY KEY,name TEXT,normalized_name TEXT UNIQUE)")
            for scope, name in zip(scopes, ("East", "West")):
                catalog.execute("INSERT INTO mycelia VALUES (?,?,?)", (scope, name, name.lower()))
                with closing(self.lib.store_type(data / f"{scope}.sqlite3")) as store:
                    self.lib.retrieval.setup(store)
                    store.teach(scope, name, scope, None, "fixture")
        reopened = Library(data, SOURCE)
        reopened.start_personal_ai("West", source_id=scopes[1])
        identity = reopened.identity(scopes[1])
        reopened.set_mycelium_root(str(self.base / "selected"))
        reopened.migrate_mind(scopes[1], confirm=True)
        reopened = Library(data, SOURCE)
        self.assertEqual(reopened.identity(scopes[1]), identity)
        self.assertEqual(reopened.layout(scopes[0]), "legacy")
        self.assertEqual(reopened.layout(scopes[1]), "manifest")
        self.assertEqual([r["text"] for r in reopened.memories(scopes[1])], ["West"])
        with self.assertRaises(KeyError):
            reopened.capture(scopes[0], "wrong")
        with self.assertRaises(KeyError):
            reopened.memories(scopes[0])

    def test_missing_claim_cannot_be_recreated_or_replaced_at_startup(self):
        claim = self.root / ".control-room-owner"
        claim.rename(self.base / "saved-owner")
        for lib in (self.lib, Library(self.data, SOURCE)):
            self.assert_blocked(lib)
            with self.assertRaises(InputError):
                lib.add_mind("Other")
        self.assertFalse(claim.exists())

    def test_replaced_mind_folder_prevents_creation_and_rebinding(self):
        self.path.parent.rename(self.root / "original")
        self.path.parent.mkdir(mode=0o700)
        with self.assertRaises(InputError):
            self.lib.add_mind("Alpha replacement")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.lib.registered_ids(), [self.scope])

    def test_stale_handle_cannot_override_new_root_policy(self):
        legacy = Library(self.base / "legacy", SOURCE)
        other = Library(legacy.root, SOURCE)
        legacy.set_mycelium_root(str(self.base / "new"))
        with self.assertRaises(InputError):
            other.start_personal_ai("Stale")
        with self.assertRaises(InputError):
            other.set_mycelium_root(str(self.base / "wrong"))
        self.assertEqual(legacy.registered_ids(), [])

    def test_previous_archive_tree_protected_after_policy_change(self):
        first = self.base / "first"
        self.lib.set_backup_policy(root=str(first))
        self.lib.backup_mind(self.scope)
        self.lib.set_backup_policy(root=str(self.base / "second"))
        lib = Library(self.data, SOURCE)
        registry = Workspaces([])
        lib.bind_workspaces(registry)
        with self.assertRaises(InputError):
            registry.add(str(first))

    def test_runtime_endpoint_cannot_remove_files(self):
        from host import Handler
        from types import SimpleNamespace
        folder = self.data / "scratch" / self.scope / "task" / "nested"
        folder.mkdir(parents=True)
        outside = self.data / "not-managed"
        outside.mkdir()
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(library=self.lib)
        handler.command = "DELETE"
        handler.runtime_scope = lambda: (set(), set(), None)
        # An id is resolved through the inventory the host builds itself, so a
        # caller can never name a path — at the wrong depth or outside it.
        for victim in (folder, outside):
            handler.body = lambda *args, victim=victim, **kwargs: {
                "ids": [str(victim.relative_to(self.data))], "confirm": True}
            with self.assertRaisesRegex(ValueError, "managed runtime store"):
                handler.configuration("/api/storage/runtime")
            self.assertTrue(victim.exists())
        # Naming no item at all is refused as well, so nothing is deleted by default.
        handler.body = lambda *args, **kwargs: {"confirm": True}
        with self.assertRaisesRegex(InputError, "Name the runtime items"):
            handler.configuration("/api/storage/runtime")
        self.assertTrue(folder.exists())

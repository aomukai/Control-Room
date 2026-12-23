"""Cross-phase lifecycle integration for disposable Mycelium installations.

Every test builds its own ``Library`` (catalog, memory store, conversation
history) under one scratch root and chains the real phases: legacy mind,
migration, retirement archive, portable backup, restore, fresh-installation
recovery, scheduler/retention, and the offline operator CLI.  Faults are real
``SIGKILL`` child processes at migration checkpoints, real missing/renamed
directories, and real HTTP/CLI subprocesses.  No production installation,
service or data is touched.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import gc
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from backup_scheduler import BackupScheduler
from conversations import SCHEMA as CHAT
from host import Handler
from memories import Library, file_digest
from pairing import Pairing
from simple_chat import SCHEMA as SIMPLE_CHAT

REPO = Path(__file__).resolve().parents[2]
PERSONAL = REPO / "personal"
SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))
SCRATCH = Path("/tmp/control-room-phase9a-6e50f9e/StorageLifecycle")

# A child host (the real Library in a separate process) that dies with SIGKILL
# at one named migration checkpoint, leaving exactly the durable state the
# checkpoint had published.
CRASH_CHILD = r'''
import os, signal, sys
from pathlib import Path
from memories import Library

class CrashingLibrary(Library):
    def _migration_checkpoint(self, step):
        if step == sys.argv[2]:
            os.kill(os.getpid(), signal.SIGKILL)

base, step, source = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
lib = CrashingLibrary(base / "data", source)
scope = lib.start_personal_ai("Alpha")["id"]
lib.capture(scope, "committed before termination", operation_id="child-op",
            provenance={"scopeId": scope, "turnId": "child-turn"})
lib.set_mycelium_root(str(base / "m"))
lib.migrate_mind(scope, confirm=True)
'''

HOLD_CHILD = r'''
import gc
import sys, time
from pathlib import Path
from memories import Library
lib = Library(Path(sys.argv[1]) / "data", Path(sys.argv[2]))
print("ready", flush=True)
time.sleep(120)
'''


@unittest.skipUnless((SOURCE / "mycelium/store.py").is_file(), "requires the native Mycelium source")
class Lifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(parents=True, exist_ok=True)

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.env = dict(os.environ,
                        PYTHONPATH=str(PERSONAL),
                        CONTROL_ROOM_MYCELIUM_SOURCE=str(SOURCE),
                        CONTROL_ROOM_TEST_SINGLE_VOLUME="1",
                        HOME=str(self.base / "home"),
                        TMPDIR=str(self.base / "tmp"),
                        XDG_DATA_HOME=str(self.base / "xdg-data"),
                        XDG_CONFIG_HOME=str(self.base / "xdg-config"))
        for name in ("home", "tmp", "xdg-data", "xdg-config"):
            (self.base / name).mkdir(mode=0o700)

    # -- fixtures ---------------------------------------------------------
    def build(self, root, *, migrate=False):
        """One realistic legacy mind: memories, provenance, association,
        conversation history (chat receipt + simple chat + workbench + plan)."""
        lib = Library(root / "data", SOURCE)
        scope = lib.start_personal_ai("Alpha")["id"]
        first = lib.capture(scope, "The release audit is sealed", operation_id="op-one",
                            provenance={"scopeId": scope, "turnId": "turn-one",
                                        "origin": "control-room", "modelProvider": "local",
                                        "model": "e2e", "configuredEffort": "high"})
        second = lib.capture(scope, "The backup destination is offline", operation_id="op-two",
                             provenance={"scopeId": scope, "turnId": "turn-two",
                                         "origin": "control-room", "modelProvider": "local",
                                         "model": "e2e", "configuredEffort": "high"})
        with lib.open(scope) as store, store.db:
            lib.associations.setup(store)
            store.db.execute("INSERT INTO associations VALUES (?,?,2,1,4,?,?)",
                             (*sorted((first["id"], second["id"])), "2026-01-02T00:00:00+00:00",
                              "2026-01-02T00:00:00+00:00"))
        with closing(sqlite3.connect(lib.state_path(scope, "chat"))) as db, db:
            db.executescript(CHAT)
            db.execute("INSERT INTO chats VALUES (?,?,?)", ("turn-1", "Lifecycle", "2026-01-01T00:00:00+00:00"))
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       ("turn-1", "turn-1", "2026-01-01T00:00:00+00:00", "What survived?",
                        "The original state", None, "native", "complete", 1, "[]", "[]"))
            db.execute("INSERT INTO outbox VALUES (?,?,?,?,?,?,?,?)",
                       ("out-2", "turn-1", "assistant", 1, "The sealed receipt", "sealed", None, first["id"]))
        with closing(sqlite3.connect(lib.root / "simple-chat.sqlite3")) as db, db:
            db.executescript(SIMPLE_CHAT)
            db.execute("INSERT INTO simple_chat_threads VALUES (?,?,?,?,?)",
                       (scope, "recovery", "thread-1", "Recovery notes", "2026-01-01T00:00:00+00:00"))
            db.execute("INSERT INTO simple_chat_turns VALUES (?,?,?,?,?,?)",
                       (scope, "recovery", 1, "user", "Keep the receipt", "2026-01-01T00:00:00+00:00"))
        with closing(sqlite3.connect(lib.state_path(scope, "workbench"))) as db, db:
            db.execute("CREATE TABLE layouts(identity TEXT PRIMARY KEY, data TEXT NOT NULL, revision INTEGER NOT NULL)")
            db.execute("INSERT INTO layouts VALUES (?,?,7)", (lib.identity(scope)["id"], "{}"))
        lib.state_path(scope, "plan").write_text(json.dumps(
            {"scope": scope, "created": "2026-01-01T00:00:00+00:00", "shadow": True}), encoding="utf8")
        if migrate:
            lib.set_mycelium_root(str(root / "m"))
            lib.migrate_mind(scope, confirm=True)
        return lib, scope, (first["id"], second["id"])

    def reopen(self, root):
        return Library(root / "data", SOURCE)

    def fingerprint(self, lib, scope):
        """The consumer-visible state a restore or migration must preserve."""
        with lib.open(scope) as store:
            ids = [row[0] for row in store.db.execute("SELECT id FROM memories ORDER BY id")]
            memories = sorted((entry, store.recall(entry)["text"]) for entry in ids)
            associations = [tuple(row) for row in store.db.execute(
                "SELECT a,b,used,confirmed,weight,first_time,updated FROM associations ORDER BY a,b")]
            provenance = lib.provenance(store, ids)
        with closing(sqlite3.connect(lib.state_path(scope, "chat"))) as db:
            chats = db.execute("SELECT id,title FROM chats ORDER BY id").fetchall()
            turns = db.execute("SELECT id,question,answer,state FROM turns ORDER BY id").fetchall()
            outbox = db.execute("SELECT id,part,body,state,receipt FROM outbox ORDER BY id").fetchall()
        with closing(sqlite3.connect(lib.root / "simple-chat.sqlite3")) as db:
            simple = db.execute("SELECT scope,preset,seq,role,body FROM simple_chat_turns "
                                "WHERE scope=? ORDER BY preset,seq", (scope,)).fetchall()
        with closing(sqlite3.connect(lib.state_path(scope, "workbench"))) as db:
            layout = db.execute("SELECT revision FROM layouts WHERE identity=?",
                                (lib.identity(scope)["id"],)).fetchone()
        return {"identity": lib.identity(scope), "memories": memories, "associations": associations,
                "provenance": provenance, "chats": chats, "turns": turns, "outbox": outbox,
                "simple": simple, "layoutRevision": layout[0] if layout else None,
                "plan": json.loads(lib.state_path(scope, "plan").read_text("utf8"))}

    def crash_child(self, step, root=None):
        root = root or self.base
        return subprocess.run([sys.executable, "-B", "-c", CRASH_CHILD, str(root), step, str(SOURCE)],
                              cwd=str(root), env=self.env, capture_output=True, text=True, timeout=120)

    def cli(self, *arguments, root=None):
        command = [sys.executable, "-B", str(PERSONAL / "recover_storage.py"),
                   "--data-root", str((root or self.base) / "data"),
                   "--mycelium-source", str(SOURCE), *arguments]
        return subprocess.run(command, cwd=str(self.base), env=self.env,
                              capture_output=True, text=True, timeout=120)

    def hold_host(self, root):
        process = subprocess.Popen([sys.executable, "-B", "-c", HOLD_CHILD, str(root), str(SOURCE)],
                                   cwd=str(root), env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)

        def stop():
            process.kill()
            process.communicate(timeout=30)

        self.addCleanup(stop)
        self.assertEqual(process.stdout.readline().strip(), "ready")
        return process

    def journal(self, lib, scope):
        with closing(lib._catalog_db()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT state,detail FROM storage_journal WHERE mind=? AND operation='migrate'",
                             (scope,)).fetchone()
            return dict(row) if row else None

    # 1. Real chain: legacy -> migrate -> archive -> backup -> restore ----
    def test_migration_archive_backup_restore_chain(self):
        lib, scope, ids = self.build(self.base)
        before = self.fingerprint(lib, scope)
        self.assertEqual(lib.layout(scope), "legacy")
        lib.set_mycelium_root(str(self.base / "m"))
        plan = lib.migration_plan(scope)
        self.assertEqual(plan["layout"], "legacy")
        self.assertEqual(plan["conflict"], False)
        self.assertTrue(plan["sufficient"])
        result = lib.migrate_mind(scope, confirm=True)
        self.assertEqual(result["layout"], "manifest")
        self.assertEqual(self.journal(lib, scope)["state"], "done")
        self.assertEqual(self.fingerprint(lib, scope), before)
        # The retirement archive is durable evidence, indexed and re-digested.
        mind = next(item for item in lib.storage_minds() if item["id"] == scope)

        archive = Path(mind["archive"])
        self.assertTrue(archive.is_file())
        indexed = next(row for row in lib.backup_index(scope) if row["kind"] == "migration-archive")
        self.assertEqual(indexed["path"], str(archive))
        self.assertEqual(indexed["sha256"], file_digest(archive))
        self.assertEqual(Path(mind["retiredSource"]), lib.root / f"{scope}.sqlite3")
        self.assertEqual(mind["retiredSourceState"], "verified")
        # Portable publication and verification.
        backup = lib.backup_mind(scope, kind="manual")
        self.assertTrue(backup["verified"])
        preview = lib.preview_restore(scope, backup["path"])
        self.assertEqual(preview["counts"], {"memories": 2, "links": 0})
        self.assertEqual(preview["archiveDigest"], backup["sha256"])
        self.assertTrue(Path(backup["path"]).is_file())
        # Mutate every consumer-visible surface, then restore the original.
        lib.capture(scope, "written after the backup", operation_id="post-backup")
        with closing(sqlite3.connect(lib.state_path(scope, "chat"))) as db, db:
            db.execute("UPDATE turns SET answer='mutated'")
            db.execute("UPDATE chats SET title='mutated'")
        with lib.open(scope) as store, store.db:
            store.db.execute("UPDATE associations SET used=9, confirmed=0")
        self.assertNotEqual(self.fingerprint(lib, scope), before)
        restored = lib.restore_backup(scope, backup["path"], confirm=True)
        self.assertEqual(restored["identity"], before["identity"])
        self.assertEqual(len(self.fingerprint(lib, scope)["memories"]), 2)
        self.assertEqual(self.fingerprint(lib, scope), before)
        self.assertEqual(lib.layout(scope), "manifest")
        kinds = [row["kind"] for row in lib.backup_index(scope)]
        self.assertEqual(sorted(kinds), ["manual", "migration-archive", "pre-restore"])
        again = next(item for item in lib.storage_minds() if item["id"] == scope)
        self.assertTrue(again["archiveAvailable"])
        self.assertEqual(again["archive"], str(archive))
        self.assertEqual(file_digest(archive), indexed["sha256"])

    # 2. SIGKILL at every migration boundary, then the restart matrix ----
    def test_interrupted_migration_boundaries_recover(self):
        cases = [
            # (checkpoint, recovery, expected journal state, expected layout)
            ("copy", ("resume",), "done", "manifest"),
            ("manifest", ("resume",), "done", "manifest"),
            ("switched", ("resume",), "done", "manifest"),
            ("copy", ("abandon",), None, "legacy"),
        ]
        for step, action, state, layout in cases:
            with self.subTest(checkpoint=step, recovery=action):
                root = self.base / f"{step}-{action[0]}"
                root.mkdir(mode=0o700)
                child = self.crash_child(step, root)
                self.assertEqual(child.returncode, -signal.SIGKILL, child.stderr)
                lib = self.reopen(root)
                scope = lib.personal_ai()["id"]
                self.assertEqual(lib.layout(scope), "manifest" if step == "switched" else "legacy")
                with self.assertRaises(Exception) as blocked:
                    lib.capture(scope, "blocked while incomplete")
                self.assertIn("recovery", str(blocked.exception).lower())
                recovered = lib.recover_migration(scope, action=action[0])
                self.assertEqual(lib.layout(scope), layout)
                row = self.journal(lib, scope)
                self.assertEqual(row["state"] if row else None, state)
                if action[0] == "abandon":
                    self.assertEqual(recovered["action"], "abandoned")
                    self.assertIsNone(recovered["journal"])
                    self.assertEqual([p.name for p in lib.mycelium_root.glob(".migration-*")], [])
                else:
                    self.assertEqual(recovered["journal"]["state"], "done")
                # Normal recall works after recovery.
                entry = lib.capture(scope, "recall works after recovery", operation_id="after-recovery")
                with lib.open(scope) as store:
                    self.assertEqual(store.recall(entry["id"])["text"], "recall works after recovery")
                reopened = self.reopen(root)
                self.assertEqual(reopened.layout(scope), layout)
                with reopened.open(scope) as store:
                    self.assertEqual(store.recall(entry["id"])["text"], "recall works after recovery")

    # 3. Fresh installation, portable recovery, identity + content --------
    def test_fresh_installation_portable_recovery(self):
        lib, scope, _ids = self.build(self.base, migrate=True)
        original = self.fingerprint(lib, scope)
        backup = lib.backup_mind(scope, kind="manual")
        # A separate empty installation: its own catalog, root and no mind.
        fresh_root = self.base / "fresh"
        fresh_root.mkdir(mode=0o700)
        fresh = Library(fresh_root / "data", SOURCE)
        self.assertEqual(fresh.storage_minds(), [])
        self.assertIsNone(fresh.personal_ai())
        preview = fresh.preview_restore(scope, backup["path"], digest=backup["sha256"])
        self.assertEqual(preview["identity"], original["identity"])
        self.assertEqual(preview["counts"], {"memories": 2, "links": 0})
        fresh.restore_backup(scope, backup["path"], confirm=True, digest=backup["sha256"])
        self.assertEqual(fresh.identity(scope), original["identity"])
        self.assertEqual(fresh.personal_ai()["id"], scope)
        # History lives in the fresh installation's own root, not the source.
        self.assertEqual(self.fingerprint(fresh, scope), original)
        # A portable archive restores into the fresh installation's own layout.
        self.assertEqual(fresh.layout(scope), "legacy")
        # A third empty installation verifies the archive before adopting it:
        # altered bytes and a wrong trusted digest are both refused.
        other = Library((self.base / "other" / "data"), SOURCE)
        tampered = self.base / "tampered.tar.gz"
        tampered.write_bytes(Path(backup["path"]).read_bytes()[:-8])
        with self.assertRaises(Exception) as refused:
            other.preview_restore(scope, tampered, digest=backup["sha256"])
        self.assertIn("checksum", str(refused.exception).lower())
        with self.assertRaises(Exception) as refused:
            other.preview_restore(scope, backup["path"], digest="0" * 64)
        self.assertIn("checksum", str(refused.exception).lower())
        self.assertIsNone(other.personal_ai())
        self.assertEqual(other.storage_minds(), [])
        # The original installation and its archive still verify.
        self.assertEqual(lib.preview_restore(scope, backup["path"])["identity"], original["identity"])
        self.assertTrue(next(item for item in lib.storage_minds() if item["id"] == scope)["archiveAvailable"])

    # 4. Scheduler and retention over a disposable policy ----------------
    def test_backup_scheduler_and_retention_revalidate(self):
        lib, scope, _ids = self.build(self.base)
        lib.set_backup_policy(interval_hours=4, retention=1)
        scheduler = BackupScheduler(lib, lib.root, autostart=False)
        try:
            self.assertTrue(scheduler.run_once())
            status = scheduler.status()
            self.assertEqual(status["state"], "complete")
            self.assertEqual(status["interval"], 4)
            self.assertIsNotNone(status["lastRun"])
            self.assertIsNotNone(status["nextDue"])
            self.assertFalse(scheduler._due(status["lastRun"] and __import__("datetime").datetime.fromisoformat(
                status["lastRun"])))
            cursor = json.loads((lib.root / "backup_scheduler.json").read_text())
            self.assertEqual(cursor["state"], "complete")
            self.assertEqual(cursor["interval"], 4)
            first = lib.backup_index(scope)[0]
            self.assertEqual(first["kind"], "scheduled")
            self.assertIsNotNone(first["verified"])
            second = lib.backup_mind(scope, kind="scheduled")
            third = lib.backup_mind(scope, kind="scheduled")
        finally:
            scheduler.close()
        self.assertEqual(len(lib.backup_index(scope)), 3)
        # The newest archive no longer validates, so retention may not drop the
        # only remaining verified copy.  Prune re-previews candidates itself.
        Path(third["path"]).write_bytes(b"substituted after publication")
        removed = lib.prune_backups(scope, confirm=True)
        self.assertEqual(removed, [first["path"]])
        remaining = lib.backup_index(scope)
        self.assertEqual([row["path"] for row in remaining], [second["path"], third["path"]])
        self.assertFalse(Path(first["path"]).exists())
        self.assertTrue(Path(second["path"]).is_file())
        self.assertEqual(lib.backup_status()["minds"][0]["verified"], 1)
        # A second sweep removes nothing: the remaining verified copy is the last.
        self.assertEqual(lib.prune_backups(scope, confirm=True), [])
        self.assertEqual(len(lib.backup_index(scope)), 2)

    # 5. Missing / substituted volumes and destinations ------------------
    def test_missing_and_substituted_volumes_refuse(self):
        lib, scope, _ids = self.build(self.base, migrate=True)
        root = lib.mycelium_root
        store = Path(lib.store_path(scope))
        # Renamed M: every write is refused with the designed action, no store.
        moved = self.base / "m-moved"
        root.rename(moved)
        try:
            with self.assertRaises(Exception) as refused:
                lib.capture(scope, "must not be written")
            self.assertIn("not available", str(refused.exception))
            self.assertFalse(root.exists())
            self.assertTrue((moved / store.relative_to(root)).is_file())
        finally:
            moved.rename(root)
        # Unmounted/re-created M: an empty replacement is never adopted.
        aside = self.base / "m-aside"
        root.rename(aside)
        root.mkdir(mode=0o700)
        try:
            with self.assertRaises(Exception) as refused:
                lib.capture(scope, "must not be written either")
            self.assertIn("volume", str(refused.exception).lower())
            self.assertEqual(list(root.iterdir()), [])
            with self.assertRaises(Exception) as refused:
                lib.migrate_mind(scope, confirm=True)
            self.assertIn("volume", str(refused.exception).lower())
            # Reopening the installation never recreates a missing store.
            reopened = self.reopen(self.base)
            with self.assertRaises(Exception) as refused:
                with reopened.open(scope):
                    pass
            self.assertIn("volume", str(refused.exception).lower())
            self.assertEqual(list(root.iterdir()), [])
        finally:
            root.rename(self.base / "m-empty")
            aside.rename(root)
        self.assertEqual(list((self.base / "m-empty").iterdir()), [])
        # A swapped external backup destination is refused, not enrolled.
        external = self.base / "external"
        lib.set_backup_policy(root=str(external))
        lib.backup_mind(scope, kind="manual")
        external.rename(self.base / "external-original")
        external.mkdir(mode=0o700)
        try:
            with self.assertRaises(Exception) as refused:
                lib.backup_mind(scope, kind="manual")
            self.assertIn("destination", str(refused.exception).lower())
            self.assertEqual(list(external.iterdir()), [])
        finally:
            external.rmdir()
            (self.base / "external-original").rename(external)
        self.assertTrue(lib.backup_mind(scope, kind="manual")["verified"])

    # 6. Archive/source evidence fails closed ----------------------------
    def test_archive_and_source_evidence_fails_closed(self):
        lib, scope, _ids = self.build(self.base, migrate=True)
        mind = next(item for item in lib.storage_minds() if item["id"] == scope)
        archive = Path(mind["archive"])

        # Same-size byte substitution: the availability check must re-digest.
        original = archive.read_bytes()
        archive.write_bytes(bytes(len(original)))
        substituted = next(item for item in lib.storage_minds() if item["id"] == scope)
        self.assertFalse(substituted["archiveAvailable"])
        self.assertEqual(substituted["archiveState"], "diverged")
        status = lib.backup_status()["minds"][0]
        self.assertEqual(status["archives"][0]["state"], "diverged")
        self.assertFalse(status["archives"][0]["available"])
        archive.unlink()
        missing = next(item for item in lib.storage_minds() if item["id"] == scope)
        self.assertEqual(missing["archiveState"], "unavailable")
        self.assertFalse(missing["archiveAvailable"])
        with self.assertRaises(Exception) as refused:
            lib.restore_backup(scope, str(archive), confirm=True)
        self.assertIn("archive", str(refused.exception).lower())
        # Deleting the retired legacy source and the journal row is still a
        # surfaced problem, never a silent "available" or an empty store.
        with closing(lib._catalog_db()) as db, db:
            db.execute("DELETE FROM storage_journal WHERE mind=?", (scope,))
        Path(mind["retiredSource"]).rename(self.base / "retired-away")
        damaged = next(item for item in lib.storage_minds() if item["id"] == scope)
        self.assertEqual(damaged["retiredSourceState"], "missing")
        self.assertEqual(damaged["archiveState"], "unavailable")
        with self.assertRaises(Exception) as refused:
            lib.capture(scope, "must fail closed")
        self.assertIn("retired", str(refused.exception).lower())
        self.assertFalse(Path(mind["retiredSource"]).exists())

    # 7. Offline CLI: read-only status, live-host and foreign-root guards -
    def test_offline_status_is_read_only_and_refuses_live_host(self):
        lib, scope, _ids = self.build(self.base, migrate=True)
        del lib
        gc.collect()  # release the in-process lease, as a stopped host would
        catalog = self.base / "data" / "control-room.sqlite3"
        before = file_digest(catalog)
        result = self.cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status["schema"], 1)
        self.assertEqual(status["dataRoot"], str((self.base / "data").resolve()))
        self.assertEqual(status["lease"], "held")
        self.assertTrue(status["root"]["registered"])
        self.assertTrue(status["root"]["available"])
        self.assertEqual(status["minds"][0]["id"], scope)
        rows = {row["operation"]: row for row in status["journal"]}
        self.assertEqual(rows["migrate"]["state"], "done")
        self.assertEqual(rows["migrate"]["mind"], scope)
        self.assertEqual(status["retiredSources"][0]["state"], "verified")
        self.assertEqual(status["migrationArchives"][0]["state"], "verified")
        self.assertEqual(before, file_digest(catalog))
        # A host holding the installation lease refuses every subcommand.
        host = self.hold_host(self.base)
        held_digest = file_digest(catalog)
        try:
            for arguments in (("status",), ("recover", scope), ("abandon", scope, "--confirm", scope),
                              ("restore-source", scope)):
                held = self.cli(*arguments)
                self.assertEqual(held.returncode, 1, (arguments, held.stdout, held.stderr))
                self.assertIn("exclusive storage ownership", held.stderr)
            self.assertIsNone(host.poll())
        finally:
            host.kill()
            host.communicate(timeout=30)
        # Those refusals changed nothing; the host's own open may have.
        self.assertEqual(held_digest, file_digest(catalog))
        # A copied catalog belongs to another installation and is refused.
        copy = self.base / "copy"
        copy.mkdir(mode=0o700)
        (copy / "data").mkdir(mode=0o700)
        for name in ("control-room.sqlite3", ".control-room-lock"):
            if (self.base / "data" / name).exists():
                (copy / "data" / name).write_bytes((self.base / "data" / name).read_bytes())
        copied = file_digest(copy / "data" / "control-room.sqlite3")
        foreign = self.cli("status", root=copy)
        self.assertEqual(foreign.returncode, 1)
        self.assertIn("another installation", foreign.stderr)
        self.assertEqual(copied, file_digest(copy / "data" / "control-room.sqlite3"))
        # A missing data root is never created.
        absent = self.base / "absent"
        missing = self.cli("status", root=absent)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("usable", missing.stderr)
        self.assertFalse(absent.exists())

    # 8. Offline recover/abandon/restore-source against real child states -
    def closed_state(self, root):
        """Read scope/journal/layout, then release the lease for the CLI."""
        lib = self.reopen(root)
        try:
            scope = lib.personal_ai()["id"]
            row = self.journal(lib, scope)
            return scope, (row or {}).get("state"), lib.layout(scope)
        finally:
            del lib
            gc.collect()

    def test_offline_recover_and_abandon(self):
        # Abandon is exact-match only and clears a disposable copy attempt.
        copy_root = self.base / "copy-case"
        copy_root.mkdir(mode=0o700)
        self.assertEqual(self.crash_child("copy", copy_root).returncode, -signal.SIGKILL)
        status = json.loads(self.cli("status", "--json", root=copy_root).stdout)
        self.assertEqual(status["journal"][0]["state"], "copy")
        self.assertTrue(status["journal"][0]["recoverable"])
        scope, state, layout = self.closed_state(copy_root)
        self.assertEqual(state, "copy")
        wrong = self.cli("abandon", scope, "--confirm", "0" * 32, root=copy_root)
        self.assertEqual(wrong.returncode, 1)
        self.assertIn("exact", wrong.stderr)
        self.assertEqual(self.closed_state(copy_root)[1], "copy")
        done = self.cli("abandon", scope, "--confirm", scope, root=copy_root)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.closed_state(copy_root)[1], None)
        self.assertEqual(self.closed_state(copy_root)[2], "legacy")
        # Resume finishes the copy attempt and normal recall works.
        resume_root = self.base / "resume-case"
        resume_root.mkdir(mode=0o700)
        child = subprocess.run([sys.executable, "-B", "-c", CRASH_CHILD, str(resume_root), "copy", str(SOURCE)],
                               cwd=str(resume_root), env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        scope, _state, _layout = self.closed_state(resume_root)
        resumed = self.cli("recover", scope, root=resume_root)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        lib = self.reopen(resume_root)
        self.assertEqual(self.journal(lib, scope)["state"], "done")
        self.assertEqual(lib.layout(scope), "manifest")
        entry = lib.capture(scope, "recall after offline resume", operation_id="offline-resume")
        with lib.open(scope) as store:
            self.assertEqual(store.recall(entry["id"])["text"], "recall after offline resume")
        del lib
        gc.collect()
        # A switched attempt is no longer disposable; done is final.
        switched_root = self.base / "switched-case"
        switched_root.mkdir(mode=0o700)
        child = subprocess.run([sys.executable, "-B", "-c", CRASH_CHILD, str(switched_root), "switched", str(SOURCE)],
                               cwd=str(switched_root), env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        scope, _state, _layout = self.closed_state(switched_root)
        refused = self.cli("abandon", scope, "--confirm", scope, root=switched_root)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("switched", refused.stderr)
        restore = self.cli("restore-source", scope, root=switched_root)
        self.assertEqual(restore.returncode, 1)
        self.assertIn("no supported offline restore", restore.stderr)
        status = json.loads(self.cli("status", "--json", root=switched_root).stdout)
        self.assertEqual(status["journal"][0]["state"], "switched")
        self.assertEqual(status["journal"][0]["detail"]["slug"], "alpha")
        self.assertTrue(status["journal"][0]["detail"]["archiveHash"])
        # The copy is retired, but the archive and type-1 evidence are not yet
        # published: the status must say so instead of claiming availability.
        self.assertEqual(status["minds"][0]["archiveState"], "missing")
        self.assertEqual(self.closed_state(switched_root)[1], "switched")
        resumed = self.cli("recover", scope, root=switched_root)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.closed_state(switched_root)[1], "done")
        final_status = json.loads(self.cli("status", "--json", root=switched_root).stdout)
        mind = final_status["minds"][0]

        self.assertEqual(mind["archiveState"], "verified")
        self.assertEqual(mind["retiredSourceState"], "verified")
        self.assertEqual(mind["archive"], final_status["journal"][0]["detail"]["archive"])
        completed = self.crash_child_complete(self.base / "done-case")
        self.assertEqual(completed, 0)
        scope, _state, _layout = self.closed_state(self.base / "done-case")
        final = self.cli("recover", scope, root=self.base / "done-case")
        self.assertEqual(final.returncode, 1)
        self.assertIn("already complete", final.stderr)
        self.assertEqual(self.cli("status", "--json", root=self.base / "done-case").returncode, 0)

    def crash_child_complete(self, root):
        root.mkdir(mode=0o700)
        child = subprocess.run([sys.executable, "-B", "-c", CRASH_CHILD, str(root), "never", str(SOURCE)],
                               cwd=str(root), env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        return child.returncode

    # 9. No HTTP route; production gates stay closed ---------------------
    def test_offline_surface_has_no_http_route(self):
        lib, scope, _ids = self.build(self.base, migrate=True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        server.library = lib
        server.presets = None
        server.auth_route = lambda _handler, _target: False
        server.conversation_route = lambda _handler, _target: False
        server.pairing = Pairing.start(lib.root, server.server_port)
        server.expected_host = f"127.0.0.1:{server.server_port}"
        thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

        def api(path, body=None, method=None, expected=200):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
            headers = {"Cookie": f"{server.pairing.cookie_name}={server.pairing.session}",
                       "Origin": f"http://{server.expected_host}",
                       "Host": server.expected_host,
                       "X-Control-Room-Client": "control-room-external-client",
                       "Content-Type": "application/json"}
            payload = json.dumps(body) if body is not None else None
            connection.request(method or ("POST" if body is not None else "GET"), path,
                               body=payload, headers=headers)
            response = connection.getresponse()
            data = json.loads(response.read() or b"{}")
            connection.close()
            self.assertEqual(response.status, expected, (path, data))
            return data

        for path in ("/api/storage/recover", "/api/storage/abandon", "/api/storage/discard",
                     "/api/storage/restore-source", "/api/recover"):
            self.assertEqual(api(path, {}, expected=404)["error"], "Resource not found.")
        # The temporary qualification gates are gone: every production mutation
        # reaches its real implementation and fails on its own evidence.
        restore = api("/api/storage/restore", {"mind": scope, "archive": "/tmp/x", "confirm": True}, expected=400)
        self.assertNotIn("disabled", restore["error"])
        migrate = api("/api/storage/migrate", {"mind": scope, "confirm": True}, expected=400)
        self.assertEqual(migrate["error"], "Already migrated or unknown journal.")
        runtime = api("/api/storage/runtime", {"confirm": True}, method="DELETE", expected=400)
        self.assertIn("runtime items", runtime["error"])
        self.assertEqual(api("/api/storage/summary")["minds"][0]["id"], scope)


if __name__ == "__main__":
    unittest.main()

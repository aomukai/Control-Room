"""Real SQLite, installed native reader and an isolated host per fault boundary."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

from backup_scheduler import BackupScheduler
from conversations import SCHEMA
from memories import InputError, Library, file_digest
from simple_chat import SCHEMA as SIMPLE

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


@unittest.skipUnless((SOURCE / "mycelium/store.py").is_file(), "requires native Mycelium")
class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.lib = Library(self.base / "data", SOURCE)
        self.scope = self.lib.start_personal_ai("Recovery")["id"]
        self.first = self.lib.capture(self.scope, "before", provenance={"scopeId": self.scope, "turnId": "t"})
        self.chat = self.lib.state_path(self.scope, "chat")

    def history(self):
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO chats VALUES ('c','title','now')")
            db.execute("""INSERT INTO turns(id,chat,created,question,answer,core,state,capture)
                          VALUES ('t','c','now','Q','checkpoint','card','complete',1)""")
            db.execute("INSERT INTO outbox VALUES ('o','t','answer',1,'before','sealed',NULL,?)", (self.first["id"],))
            db.execute("INSERT INTO outbox VALUES ('p','t','answer',2,'later','queued',NULL,NULL)")
            db.execute("""INSERT INTO pending_decisions(id,scope,conversation,turn,question,created,continuation)
                          VALUES ('decision',?,'c','t','continue?','now','sealed recovery payload')""", (self.scope,))
            db.execute("INSERT INTO execution_grants VALUES (?,'c','workspace','PRIVATE-GRANT','x','a','b')", (self.scope,))
            db.execute("INSERT INTO processing_settings VALUES (1,'SECRET-CONFIG','{}',1)")
        with closing(sqlite3.connect(self.lib.root / "simple-chat.sqlite3")) as db, db:
            db.executescript(SIMPLE)
            for scope, body in [(self.scope, "my chat"), ("other", "OTHER-MIND")]:
                db.execute("INSERT INTO simple_chat_turns VALUES (?,'card',1,'user',?,'now')", (scope, body))
            db.execute("INSERT INTO simple_chat_plan_bindings VALUES (?,'thread','SECRET-AUTH','model')", (self.scope,))

    def test_fresh_without_catalog_and_scoped_replacement(self):
        self.history()
        self.lib.state_path(self.scope, "plan").write_text(json.dumps({"scope": self.scope, "shadow": True}))
        with closing(sqlite3.connect(self.lib.state_path(self.scope, "workbench"))) as db, db:
            db.execute("CREATE TABLE layouts(identity TEXT PRIMARY KEY,data TEXT NOT NULL,revision INTEGER NOT NULL)")
            db.execute("INSERT INTO layouts VALUES (?, '{}', 7)", (self.lib.identity(self.scope)["id"],))
        second = self.lib.capture(self.scope, "associated")
        with self.lib.open(self.scope) as store, store.db:
            self.lib.associations.setup(store)
            store.db.execute("INSERT INTO associations VALUES (?,?,2,1,4,'a','b')",
                             sorted([self.first["id"], second["id"]]))
        (self.lib.root / "chatgpt-auth.json").write_text("AUTH-FILE")
        row = self.lib.backup_mind(self.scope)
        archive = self.base / "portable.tar.gz"
        shutil.copyfile(row["path"], archive)
        with gzip.open(archive, "rb") as stream:
            data = stream.read()
        for secret in (b"PRIVATE-GRANT", b"SECRET-CONFIG", b"SECRET-AUTH", b"OTHER-MIND", b"AUTH-FILE"):
            self.assertNotIn(secret, data)
        identity = self.lib.identity(self.scope)
        with closing(sqlite3.connect(self.chat)) as db, db:
            db.execute("UPDATE turns SET answer='changed'")
        self.lib.restore_backup(self.scope, row["path"], confirm=True)
        with closing(sqlite3.connect(self.chat)) as db:
            self.assertEqual(db.execute("SELECT answer FROM turns").fetchone()[0], "checkpoint")
        with closing(sqlite3.connect(self.lib.root / "simple-chat.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM simple_chat_turns").fetchone()[0], 2)
        self.lib.root.rename(self.base / "offline")
        fresh = Library(self.base / "fresh", SOURCE)
        with self.assertRaises(InputError):
            fresh.restore_backup(self.scope, archive, confirm=True)
        fresh.restore_backup(self.scope, archive, digest=row["sha256"], confirm=True)
        fresh = Library(fresh.root, SOURCE)
        self.assertEqual(fresh.personal_ai()["identity"], identity)
        self.assertEqual(fresh.backup_index(), [])
        self.assertTrue(json.loads(fresh.state_path(self.scope, "plan").read_text())["shadow"])
        with closing(sqlite3.connect(fresh.state_path(self.scope, "workbench"))) as db:
            self.assertEqual(db.execute("SELECT revision FROM layouts").fetchone()[0], 7)
        with fresh.open(self.scope) as store:
            self.assertEqual(store.db.execute("SELECT used FROM associations").fetchone()[0], 2)
            self.assertEqual(fresh.provenance(store, [self.first["id"]])[self.first["id"]]["turnId"], "t")
        with closing(sqlite3.connect(fresh.state_path(self.scope, "chat"))) as db:
            self.assertEqual(db.execute("SELECT receipt FROM outbox WHERE state='sealed'").fetchone()[0], self.first["id"])
            self.assertEqual(db.execute("SELECT body FROM outbox WHERE state='queued'").fetchone()[0], "later")
            self.assertEqual(db.execute("SELECT continuation FROM pending_decisions").fetchone()[0], "sealed recovery payload")
        with closing(sqlite3.connect(fresh.root / "simple-chat.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT body FROM simple_chat_turns").fetchall(), [("my chat",)])

    def test_migrated_wal_safety_and_waiting_writer(self):
        self.lib.set_mycelium_root(str(self.base / "live"))
        self.lib.migrate_mind(self.scope, confirm=True)
        row = self.lib.backup_mind(self.scope)
        ready, release = threading.Event(), threading.Event()
        def pause(step):
            if step == "prepared":
                ready.set()
                release.wait(10)
        self.lib._backup_checkpoint = pause
        with closing(sqlite3.connect(self.lib.store_path(self.scope))) as writer, ThreadPoolExecutor(2) as pool:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("BEGIN")
            writer.execute("SELECT count(*) FROM memories").fetchone()
            self.lib.capture(self.scope, "committed WAL")
            self.assertGreater(Path(str(self.lib.store_path(self.scope))+"-wal").stat().st_size, 0)
            future = pool.submit(self.lib.restore_backup, self.scope, row["path"], confirm=True)
            self.assertTrue(ready.wait(10))
            writer.close()
            capture = pool.submit(self.lib.capture, self.scope, "after")
            try:
                with self.assertRaises(TimeoutError):
                    capture.result(.15)
            finally:
                release.set()
            result = future.result(15)
            capture.result(15)
        self.assertEqual(self.lib.preview_restore(self.scope, result["safety"]["path"])["counts"]["memories"], 2)
        self.assertEqual({r["text"] for r in self.lib.memories(self.scope)}, {"before", "after"})

    def test_adversarial_archive_reverified_even_if_index_hash_changed(self):
        row = self.lib.backup_mind(self.scope)
        path = Path(row["path"])
        original = path.read_bytes()
        with tarfile.open(path) as tar:
            members = {e.name: tar.extractfile(e).read() for e in tar}
        for fault in ("duplicate", "link", "unexpected", "../escape", "truncated", "identity", "version", "digest", "schema"):
            with self.subTest(fault=fault):
                changed = dict(members)
                meta = json.loads(changed["meta.json"])
                if fault == "identity":
                    meta["identity"]["id"] = "f"*32
                if fault == "version":
                    meta["version"] = 44
                if fault == "digest":
                    meta["sha256"]["manifest.json"] = "a"*64
                if fault == "schema":
                    member = self.scope + ".sqlite3"
                    fake = self.base / "incompatible"
                    fake.write_bytes(changed[member])
                    with closing(sqlite3.connect(fake)) as db:
                        db.execute("PRAGMA user_version=99")
                    changed[member] = fake.read_bytes()
                    manifest = json.loads(changed["manifest.json"])
                    manifest["store"]["integrity"] = meta["sha256"][member] = file_digest(fake)
                    changed["manifest.json"] = json.dumps(manifest).encode()
                    from hashlib import sha256
                    meta["sha256"]["manifest.json"] = sha256(changed["manifest.json"]).hexdigest()
                changed["meta.json"] = json.dumps(meta).encode()
                with tarfile.open(path, "w:gz", format=tarfile.USTAR_FORMAT) as tar:
                    for name, content in changed.items():
                        entry = tarfile.TarInfo(name)
                        entry.size = len(content)
                        tar.addfile(entry, io.BytesIO(content))
                    if fault in ("duplicate", "link", "unexpected", "../escape"):
                        entry = tarfile.TarInfo("meta.json" if fault == "duplicate" else fault)
                        entry.size = 1
                        if fault == "link":
                            entry.type = tarfile.SYMTYPE
                            entry.linkname = "../escape"
                        tar.addfile(entry, io.BytesIO(b"x"))
                if fault == "truncated":
                    path.write_bytes(original[:-5])
                with closing(self.lib._catalog_db()) as db, db:
                    db.execute("UPDATE backup_index SET sha256=?,bytes=?", (file_digest(path), path.stat().st_size))
                with self.assertRaises(InputError):
                    self.lib.restore_backup(self.scope, path, confirm=True)
                self.assertEqual(self.lib.journal(), [])
                self.assertFalse((self.lib.root / "escape").exists())
        self.assertEqual(self.lib.memories(self.scope)[0]["text"], "before")

    def test_destinations_and_capacity(self):
        lib = self.lib
        lib.backup_mind(self.scope)
        default = lib.backup_root()
        default.rename(self.base / "old")
        with self.assertRaises(InputError):
            lib.backup_mind(self.scope)
        self.assertFalse(default.exists())
        default.mkdir()
        with self.assertRaises(InputError):
            lib.backup_mind(self.scope)
        external = self.base / "external"
        lib.set_backup_policy(root=str(external))
        row = lib.backup_mind(self.scope)
        folder = Path(row["path"]).parent
        folder.chmod(0o500)
        try:
            with self.assertRaises(InputError):
                lib.backup_mind(self.scope)
        finally:
            folder.chmod(0o700)
        with patch("storage_backup.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaises(InputError):
                lib.backup_mind(self.scope)
        folder.rename(external / "substituted")
        folder.mkdir()
        with self.assertRaises(InputError):
            lib.backup_mind(self.scope)
        external.rename(self.base / "disconnected")
        with self.assertRaises(InputError):
            lib.backup_mind(self.scope)
        self.assertFalse(external.exists())
        lib.set_backup_policy(root="")
        self.assertFalse(lib.backup_policy()["external"])
        with self.assertRaises(InputError):
            lib.backup_mind(self.scope)

    def test_scheduler_cursor_and_single_owner_and_retry(self):
        lib = self.lib
        scheduler = BackupScheduler(lib, lib.root)
        try:
            initial = scheduler.status()["nextDue"]
            with self.assertRaises(ValueError):
                BackupScheduler(Library(lib.root, SOURCE), lib.root)
        finally:
            scheduler.close()
        scheduler = BackupScheduler(lib, lib.root)
        try:
            self.assertEqual(initial, scheduler.status()["nextDue"])
            with patch.object(lib, "backup_all", return_value=[]):
                self.assertTrue(scheduler.run_once())
            self.assertEqual(scheduler.status()["state"], "complete")
            self.assertIsNotNone(scheduler.status()["lastRun"])
            self.assertNotEqual(initial, scheduler.status()["nextDue"])
            self.assertIsNone(scheduler.status()["retryAt"])
        finally:
            scheduler.close()
        lib.set_backup_policy(interval_hours=4)
        scheduler = BackupScheduler(lib, lib.root)
        try:
            self.assertNotEqual(initial, scheduler.status()["nextDue"])
            self.assertTrue(scheduler._due(datetime.now(timezone.utc)+timedelta(hours=5)))
            ready, release = threading.Event(), threading.Event()
            def hold(step):
                if step == "partial":
                    ready.set()
                    release.wait(10)
            lib._backup_checkpoint = hold
            with ThreadPoolExecutor(2) as pool:
                sweep = pool.submit(scheduler.run_once)
                self.assertTrue(ready.wait(10))
                manual = pool.submit(lib.backup_mind, self.scope)
                try:
                    with self.assertRaises(TimeoutError):
                        manual.result(.15)
                finally:
                    release.set()
                self.assertTrue(sweep.result(15))
                self.assertTrue(manual.result(15)["verified"])
        finally:
            scheduler.close()

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires process termination")
    def test_real_process_death(self):
        child = """
from pathlib import Path
import os, signal, sys, sqlite3
from conversations import SCHEMA
from memories import Library
lib = Library(Path(sys.argv[1]), Path(sys.argv[2]))
scope = lib.start_personal_ai("Child")["id"]
lib.capture(scope, "before")
chat = lib.state_path(scope, "chat")
db = sqlite3.connect(chat)
db.executescript(SCHEMA)
db.execute("INSERT INTO chats VALUES ('c','old history','now')")
db.commit()
db.close()
step = sys.argv[3]
def kill(point):
    if point == step:
        os.kill(os.getpid(), signal.SIGKILL)
if step in ("partial","published","indexed"):
    lib._backup_checkpoint = kill
row = lib.backup_mind(scope)
lib.capture(scope, "after")
db = sqlite3.connect(chat)
db.execute("UPDATE chats SET title='new history'")
db.commit()
db.close()
lib._backup_checkpoint = kill
lib.restore_backup(scope, row["path"], confirm=True)
"""
        for step in ("partial", "published", "indexed", "prepared", "applying", "installed-store",
                     "installed-history", "registry", "restore-switched", "restore-done"):
            with self.subTest(step=step):
                root = self.base / step
                result = subprocess.run([sys.executable, "-B", "-c", child, root, SOURCE, step],
                                        cwd=self.base, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                                        timeout=45)
                self.assertEqual(result.returncode, -signal.SIGKILL)
                lib = Library(root, SOURCE)
                scope = lib.personal_ai()["id"]
                index = lib.backup_index(scope)
                if step in ("partial", "published", "indexed"):
                    self.assertEqual(index, [])
                    self.assertTrue(lib.backup_mind(scope)["verified"])
                else:
                    with self.assertRaises(InputError):
                        lib.capture(scope, "premature")
                    result = lib.restore_backup(scope, index[0]["path"], confirm=True)
                    self.assertEqual(result["counts"]["memories"], 1)
                    self.assertEqual(lib.memories(scope)[0]["text"], "before")
                    self.assertEqual(len(lib.backup_index(scope)), 2)
                    with closing(sqlite3.connect(lib.state_path(scope, "chat"))) as db:
                        self.assertEqual(db.execute("SELECT title FROM chats").fetchone()[0], "old history")
    def test_substituted_after_partial_preserves_old_archive(self):
        row = self.lib.backup_mind(self.scope)
        root = self.lib.backup_root()
        offline = self.base / "offline"
        def detach(step):
            if step == "partial":
                root.rename(offline)
                (root / self.scope).mkdir(parents=True)
        self.lib._backup_checkpoint = detach
        with self.assertRaises(InputError):
            self.lib.backup_mind(self.scope)
        self.assertEqual(list((root / self.scope).iterdir()), [])
        self.assertEqual(file_digest(offline / self.scope / Path(row["path"]).name), row["sha256"])
        self.assertEqual(len(self.lib.backup_index()), 1)
        self.assertFalse(self.lib.backup_status()["policy"]["available"])

    def test_intervening_write_does_not_get_overwritten_on_resume(self):
        first = self.lib.backup_mind(self.scope)
        self.lib.capture(self.scope, "later")
        def interrupt(step):
            if step == "prepared":
                raise KeyboardInterrupt
        self.lib._backup_checkpoint = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.lib.restore_backup(self.scope, first["path"], confirm=True)
        path = self.lib.store_path(self.scope)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE memories SET source='intervening'")
        fresh = Library(self.lib.root, SOURCE)
        with self.assertRaisesRegex(InputError, "diverged"):
            fresh.restore_backup(self.scope, first["path"], confirm=True)
        with self.assertRaises(InputError):
            fresh.capture(self.scope, "forbidden")
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories WHERE source='intervening'").fetchone()[0], 2)

    def test_archive_substitution_and_failed_activation_stay_fenced(self):
        first = self.lib.backup_mind(self.scope)
        self.lib.capture(self.scope, "later")
        second = self.lib.backup_mind(self.scope)
        shutil.copyfile(second["path"], first["path"])
        with self.assertRaises(InputError):
            self.lib.preview_restore(self.scope, first["path"])
        self.lib.capture(self.scope, "another")
        with patch.object(self.lib, "open", side_effect=InputError("failed reopen")):
            with self.assertRaisesRegex(InputError, "failed reopen"):
                self.lib.restore_backup(self.scope, second["path"], confirm=True)
        fresh = Library(self.lib.root, SOURCE)
        with self.assertRaises(InputError):
            fresh.capture(self.scope, "too early")
        fresh.restore_backup(self.scope, second["path"], confirm=True)
        self.assertEqual(len(fresh.memories(self.scope)), 2)

    def test_catch_up_once_after_restart_and_cross_process_exclusion(self):
        lib = self.lib
        lib.set_backup_policy(interval_hours=1)
        past = datetime.now(timezone.utc) - timedelta(days=3)
        with patch("backup_scheduler._now", return_value=past):
            scheduler = BackupScheduler(lib, lib.root)
            scheduler.close()
        completed = threading.Event()
        sweep = lib.backup_all
        def run(**kwargs):
            result = sweep(**kwargs)
            completed.set()
            return result
        with patch.object(lib, "backup_all", side_effect=run) as calls:
            scheduler = BackupScheduler(lib, lib.root, autostart=True)
            try:
                self.assertTrue(completed.wait(15))
                child = """
from pathlib import Path
from backup_scheduler import BackupScheduler
from memories import Library
import sys
try:
    BackupScheduler(Library(Path(sys.argv[1]), Path(sys.argv[2])), Path(sys.argv[1]))
except ValueError as exc:
    sys.exit(0 if "ownership" in str(exc) else 2)
sys.exit(3)
"""
                result = subprocess.run([sys.executable, "-B", "-c", child, lib.root, SOURCE], cwd=self.base,
                                        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                                        timeout=30)
                self.assertEqual(result.returncode, 0)
            finally:
                scheduler.close()
            self.assertEqual(calls.call_count, 1)
        restarted = BackupScheduler(lib, lib.root)
        try:
            self.assertFalse(restarted._due(datetime.now(timezone.utc)))
            self.assertTrue(restarted.status()["lastRun"])
        finally:
            restarted.close()

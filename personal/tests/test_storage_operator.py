"""Operator routes over real paired HTTP with disposable application state."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from host import Handler
from memories import Library
from pairing import Pairing
from storage_platform import check_folder

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))


@unittest.skipUnless((SOURCE / "mycelium/store.py").is_file(), "requires Mycelium")
class OperatorStorage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.lib = Library(self.base / "data", SOURCE)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        self.server.library = self.lib
        self.pair = self.server.pairing = Pairing.start(self.lib.root, self.server.server_port)
        self.server.expected_host = self.pair.host
        self.worker = threading.Thread(target=self.server.serve_forever)
        self.worker.start()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.server.shutdown)

    def api(self, path, data=None, *, method=None, expected=200, authenticated=True):
        # A raw HTTP client carries no Sec-Fetch-* header, so it is a
        # non-browser external client and marks itself as one: writes are then
        # accepted without a build stamp (host.dispatch).
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as client:
            headers = {"Content-Type": "application/json",
                       "X-Control-Room-Client": "control-room-external-client"}
            if authenticated:
                headers["Cookie"] = f"{self.pair.cookie_name}={self.pair.session}"
            client.request(method or ("GET" if data is None else "POST"), "/api/" + path,
                           json.dumps(data) if data is not None else None, headers)
            response = client.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            return result

    def test_first_start_preview_and_relocation_refusal(self):
        other = Library(self.base / "original", SOURCE, mycelium_root=self.base / "original-minds")
        mind = other.start_personal_ai("Earlier")
        directory = other.mycelium_root
        missing = directory / "incomplete"
        missing.mkdir()
        (missing / "store.sqlite3").touch()
        preview = self.api("storage/discover", dict(path=str(directory)))["candidates"]
        self.assertIn(mind["identity"], [r.get("identity") for r in preview])
        self.assertTrue(any(r["status"] == "invalid" for r in preview))
        self.assertIsNone(self.lib.personal_ai())
        self.api("storage/root", dict(path=str(directory)), expected=400)
        selected = self.base / "selected"
        self.api("storage/root", dict(path=str(selected), dryRun=True))
        self.assertFalse(selected.exists())
        self.api("storage/root", dict(path=str(selected)))
        mind = self.api("personal-ai", dict(name="New"), expected=201)
        renamed = self.api("personal-ai", dict(name="Renamed"), method="PUT")["mind"]
        self.assertEqual(renamed["identity"]["id"], mind["identity"]["id"])
        relocated = self.api("storage/root", dict(path=str(self.base / "new")))
        self.assertTrue(relocated["changed"])
        self.assertEqual(relocated["mindsToRelocate"], [renamed["id"]])
        reopened = Library(self.lib.root, SOURCE)
        self.assertEqual(reopened.personal_ai(), renamed)
        self.assertEqual(reopened.mycelium_root, self.base / "new")
        self.assertEqual(reopened.layout(renamed["id"]), "manifest")
        self.assertEqual(reopened.store_path(renamed["id"]).parent.parent, self.base / "new")

    def test_missing_or_incompatible_legacy_cannot_create_replacement(self):
        mind = self.lib.create("Legacy")
        path = self.lib.store_path(mind["id"])
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version=999")
        body = dict(name="Original", sourceId=mind["id"])
        self.api("personal-ai", body, expected=400)
        path.rename(self.base / "away")
        self.api("personal-ai", body, expected=400)
        self.api("personal-ai", dict(name="Empty", sourceId=None), expected=400)
        self.assertFalse(path.exists())
        self.assertIsNone(self.lib.personal_ai())
        self.assertEqual(self.lib.registered_ids(), [mind["id"]])

    def test_status_rechecks_actual_backup_and_volume(self):
        root = self.base / "live"
        self.lib.set_mycelium_root(str(root))
        scope = self.lib.start_personal_ai("Alpha")["id"]
        self.api("storage/summary", authenticated=False, expected=401)
        self.api("storage/summary", {}, expected=404)
        self.lib.backup_mind(scope, kind="pre-restore")
        self.assertIsNone(self.api("storage/summary")["minds"][0]["lastBackup"])
        row = self.lib.backup_mind(scope)
        status = self.api("storage/summary")
        self.assertEqual(status["version"], 1)
        self.assertEqual(status["settingsUrl"], f"http://{self.pair.host}/#storage-settings")
        self.assertEqual(status["minds"][0]["lastBackup"], row["created"])
        self.assertEqual(status["minds"][0]["lastAttempt"]["state"], "published")
        self.assertNotIn(row["path"], json.dumps(status))
        self.assertNotIn("journal", status)
        self.assertFalse(status["automaticScheduling"])
        Path(row["path"]).write_bytes(b"corrupt")
        self.assertEqual(self.api("storage/summary")["minds"][0]["verified"], 0)
        root.rename(self.base / "removed")
        root.mkdir(mode=0o700)
        status = self.api("storage/summary")
        self.assertFalse(status["volumeAvailable"] or status["minds"][0]["available"])
        self.api("storage/backups", dict(action="backup", mind=scope), expected=400)
        self.assertEqual(self.api("storage/summary")["minds"][0]["lastAttempt"]["state"], "failed")
        self.assertFalse(status["backup"]["available"])
        self.assertFalse(list(root.iterdir()))

    def test_migration_estimate_and_production_gates(self):
        scope = self.lib.start_personal_ai("Alpha")["id"]
        self.lib.set_mycelium_root(str(self.base / "new"))
        plan = self.api("storage/migrate", dict(mind=scope, dryRun=True))
        self.assertIn("target", plan)
        self.assertFalse(Path(plan["target"]).exists())
        migrated = self.api("storage/migrate", dict(mind=scope, confirm=True))
        self.assertEqual(migrated["layout"], "manifest")
        self.api("storage/restore", dict(mind=scope, archive="unused", confirm=True), expected=400)
        self.api("storage/backups", dict(action="prune"), expected=400)
        self.api("storage/runtime", {}, method="DELETE", expected=400)
        self.api("minds/delete", dict(id=scope), expected=400)
        self.assertIsNone(self.api("storage/operation"))
        self.lib._journal_write(scope, "migrate", "copy", {"secret": "internal"})
        status = self.api("storage")
        self.assertNotIn("internal", json.dumps(status))
        self.assertEqual(self.api("storage/summary")["minds"][0]["recoveryRequired"], ["migrate"])
        self.server.personal_dashboard = True
        self.api("storage/root", dict(path="unused"), expected=403)
        self.api("storage/adopt", dict(path="unused"), expected=403)
        self.api("storage/cutover", dict(target="unused"), expected=403)
        self.api("storage/summary", expected=503)
        self.assertTrue(self.api("storage")["readOnly"])

    def test_explicit_selection_revalidates_preview(self):
        first = self.lib.create("North")
        second = self.lib.create("South")
        choices = self.api("personal-ai")["existing"]
        self.assertEqual({row["id"] for row in choices}, {first["id"], second["id"]})
        self.assertTrue(all(row["available"] for row in choices))
        self.api("personal-ai", dict(name="Automatic"), expected=400)
        chosen = self.api("personal-ai", dict(name="South", sourceId=second["id"]), expected=201)
        self.assertEqual(chosen["id"], second["id"])
        with self.assertRaises(KeyError):
            self.lib.memories(first["id"])
        with closing(sqlite3.connect(self.lib.store_path(second["id"]))) as db:
            db.execute("PRAGMA user_version=999")
        self.assertFalse(next(m["available"] for m in self.api("storage/summary")["minds"] if m["active"]))
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            self.lib.capture(second["id"], "must not commit")

    def test_setup_marker_cannot_authorize_deletion(self):
        victim = self.base / "keep"
        victim.write_text("preserve")
        marker = self.lib.root / (".setup-" + "a" * 32)
        marker.write_text(str(victim))
        self.api("personal-ai", dict(name="Replacement"), expected=400)
        self.assertIn(marker.name, self.api("storage")["incompleteSetup"])
        self.assertEqual(victim.read_text(), "preserve")
        self.assertTrue(marker.exists())

    def test_portability_filters(self):
        target = self.base / "new"
        # An unsupported or volatile filesystem is warned about, never refused.
        with patch("storage_platform.filesystem", return_value="exfat"):
            with self.assertLogs("storage_platform", level="WARNING"):
                plan = self.lib.set_mycelium_root(str(target), dry_run=True)
            self.assertEqual(plan["filesystem"], "exfat")
            self.assertFalse(plan["changed"])
            if sys.platform.startswith("linux"):
                self.assertEqual(check_folder(self.base, backup=True), "exfat")
        with patch("storage_platform.filesystem", return_value="tmpfs"):
            with self.assertLogs("storage_platform", level="WARNING"):
                self.assertEqual(check_folder(self.base), "tmpfs")
        with patch("storage_platform.filesystem", return_value="nfs"):
            with self.assertLogs("storage_platform", level="WARNING"):
                self.assertEqual(check_folder(self.base, backup=True), "nfs")
        with patch("storage_platform.shutil.disk_usage", side_effect=AttributeError):
            error = self.api("storage/root", dict(path=str(target), dryRun=True), expected=400)
            self.assertIn("free space", error["error"])
        with patch("storage_platform.filesystem", return_value="ntfs"), patch("sys.platform", "win32"):
            with self.assertLogs("storage_platform", level="WARNING"):
                self.assertEqual(check_folder(self.base, backup=True), "ntfs")
        # A target that cannot be written is still a hard refusal.
        readonly = self.base / "readonly"
        readonly.mkdir()
        os.chmod(readonly, 0o500)
        self.addCleanup(os.chmod, readonly, 0o700)
        with patch("storage_platform.filesystem", return_value="ext4"):
            with self.assertRaisesRegex(ValueError, "Read-only"):
                check_folder(readonly)
        self.assertFalse(target.exists())

    @unittest.skipUnless(os.environ.get("MERCURY_TEST_CLIENT"), "optional external Mercury client")
    def test_real_mercury_client_in_separate_process(self):
        self.lib.start_personal_ai("Fixture")
        script = """
import runpy, sys
client = runpy.run_path(sys.argv[1])
connection = client['ControlRoomClient'](sys.argv[2], timeout=5)
try:
    status = connection.request('GET', '/api/storage/summary')
except client['ControlRoomError'] as error:
    assert sys.argv[3] == 'offline' and error.status == 503
else:
    assert sys.argv[3] == 'online' and status['minds'][0]['name'] == 'Fixture'
    assert status['version'] == 1 and status['settingsUrl'].endswith('/#storage-settings')
"""
        args = [sys.executable, "-B", "-c", script, os.environ["MERCURY_TEST_CLIENT"], str(self.lib.root)]
        subprocess.run([*args, "online"], check=True, timeout=15)
        self.server.shutdown()
        self.server.server_close()
        subprocess.run([*args, "offline"], check=True, timeout=15)

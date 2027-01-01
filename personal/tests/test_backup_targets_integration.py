"""Cross-service integration: CR BackupTargets -> Mercury admin routes -> ControlRoomClient -> hub.

The whole backup-administration path runs for real except the innermost hub: a
loopback stand-in serves ``/api/storage/*`` and ``/api/personal-ai``, so the CR
manager drives its adapter wire against the mercury-next proxy, the proxy's
administration layer operates a real ``ControlRoomClient`` — with a real pairing
file, a derived session cookie and the external-client write marker — and
refusals and outages map back through both services as the operator sees them.
No model, no Mycelium store: disposable temp roots only.

Skipped unless the mercury-next source tree is present (``MERCURY_NEXT_SRC``,
default /home/aomukai/mercury-next/src).

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app_registry import AppRegistry, ROLES
from backup_targets import CONFIRMED, BackupTargets, TargetUnavailable
from memories import InputError

MERCURY_NEXT_SRC = os.environ.get("MERCURY_NEXT_SRC", "/home/aomukai/mercury-next/src")
SECRET = "integration-admin-secret"


class HubHandler(BaseHTTPRequestHandler):
    """The Control Room hub stand-in: scripted answers, every call recorded."""

    def log_message(self, fmt, *args):
        pass

    def _handle(self, method):
        if getattr(self.server, "outage", False):
            self.close_connection = True            # close with no reply: an unreachable hub
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
        headers = {key.lower(): value for key, value in self.headers.items()}
        self.server.calls.append((method, self.path, body, headers))
        plan = self.server.plan.get((method, self.path))
        status, payload = plan.popleft() if plan else (200, {})
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class StubLibrary:
    """The manager needs a root path for its state file and local-scope checks."""

    def __init__(self, root):
        self.root = str(root)

    def registered_ids(self):
        return []

    def backup_root(self):
        return Path(self.root)


@unittest.skipUnless(Path(MERCURY_NEXT_SRC).is_dir(), f"mercury-next source missing: {MERCURY_NEXT_SRC}")
class BackupTargetsIntegration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        store = root / "store"
        store.mkdir()
        saved = {key: os.environ.get(key) for key in
                 ("CONTROL_ROOM_MERCURY_ADMIN_SECRET", "CONTROL_ROOM_MERCURY_NOTIFY_SECRET",
                  "MERCURY_PERSONAL_ROOT", "MERCURY_CONFIG")}

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore)
        # Both services read the admin secret from the environment; the notify
        # secret is a distinct credential and must never satisfy administration.
        # Mercury reaches its hub through the pairing file under this store root.
        os.environ["CONTROL_ROOM_MERCURY_ADMIN_SECRET"] = SECRET
        os.environ["CONTROL_ROOM_MERCURY_NOTIFY_SECRET"] = "integration-notify-secret"
        os.environ["MERCURY_PERSONAL_ROOT"] = str(store)
        os.environ["MERCURY_CONFIG"] = str(root / "absent.json")
        if MERCURY_NEXT_SRC not in sys.path:
            sys.path.insert(0, MERCURY_NEXT_SRC)

        from mercury import proxy
        from mercury.control_room import CLIENT_MARKER, PAIRING_APP_ID
        self.client_marker = CLIENT_MARKER

        self.proxy_server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        threading.Thread(target=self.proxy_server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.proxy_server.shutdown(), self.proxy_server.server_close()))

        self.hub = ThreadingHTTPServer(("127.0.0.1", 0), HubHandler)
        self.hub.calls = []
        self.hub.plan = {}
        self.hub.outage = False
        threading.Thread(target=self.hub.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.hub.shutdown(), self.hub.server_close()))

        # The pairing file the real ControlRoomClient reads: application id, a
        # 32-byte key and the hub port; the session cookie derives from these.
        db = sqlite3.connect(store / "browser-pairing.sqlite3")
        try:
            db.execute(f"PRAGMA application_id = {PAIRING_APP_ID}")
            db.execute("CREATE TABLE pairing (id INTEGER PRIMARY KEY,"
                       " key BLOB NOT NULL, port INTEGER NOT NULL)")
            db.execute("INSERT INTO pairing (id, key, port) VALUES (1, ?, ?)",
                       (bytes(range(32)), self.hub.server_address[1]))
            db.commit()
        finally:
            db.close()

        self.registry = AppRegistry(root)
        _record, issued = self.registry.enroll("mercury", list(ROLES))
        self.registry.register("mercury", issued, name="Mercury", kind="assistant",
                               endpoint=f"http://127.0.0.1:{self.proxy_server.server_address[1]}")
        self.targets = BackupTargets(StubLibrary(root), self.registry)
        self.addCleanup(self.targets.close)
        self.targets.bind("mercury", "mercury")

    # -- helpers -------------------------------------------------------------------

    def hub_calls(self):
        return [(method, path, body) for method, path, body, _ in self.hub.calls]

    def history(self):
        return self.targets.get("mercury")["target"]["history"]

    # -- the path itself -------------------------------------------------------------

    def test_describe_reports_the_bound_store_without_touching_the_hub(self):
        view = self.targets.get("mercury")
        self.assertEqual(view["target"]["adapter"], "mercury")
        description = view["description"]
        self.assertEqual(description, {"adapter": "mercury", "appId": "mercury",
                                       "activeStore": os.environ["MERCURY_PERSONAL_ROOT"]})
        self.assertNotIn("unavailable", view)
        self.assertEqual(self.hub.calls, [])

    def test_an_operation_round_trip_reaches_the_hub_with_its_session_cookie(self):
        self.hub.plan[("GET", "/api/storage/backups")] = deque([(200, {"policy": {"intervalHours": 24}})])
        result = self.targets.operation("mercury", "status", {})
        self.assertEqual(result, {"policy": {"intervalHours": 24}})
        method, path, body, headers = self.hub.calls[0]
        self.assertEqual((method, path, body), ("GET", "/api/storage/backups", None))
        cookie_name = f"control_room_session_{self.hub.server_address[1]}"
        self.assertIn(cookie_name, headers.get("cookie", ""))     # a real client derives it
        self.assertNotIn("x-control-room-client", headers)        # reads carry no write marker

    def test_operations_traverse_both_services_with_forced_confirmations(self):
        self.hub.plan[("POST", "/api/storage/backups")] = deque([(200, {"backedUp": ["m1"]})])
        self.hub.plan[("POST", "/api/storage/prune")] = deque([(200, {"removed": 2})])
        self.hub.plan[("GET", "/api/personal-ai")] = deque([(200, {"mind": {"id": "m7"},
                                                                   "existing": []})])
        self.hub.plan[("POST", "/api/storage/preview")] = deque([(200, {"preview": {"ok": True}})])

        result = self.targets.operation("mercury", "backup", {"mind": "m1"})
        self.assertEqual(result, {"backedUp": ["m1"]})
        self.targets.operation("mercury", "prune", {"confirm": True})
        preview = self.targets.operation("mercury", "previewRestore", {"archive": "a.sqlite3"})
        self.assertEqual(preview, {"preview": {"ok": True}})

        self.assertEqual(self.hub_calls(), [
            ("POST", "/api/storage/backups", {"action": "backup", "mind": "m1"}),
            ("POST", "/api/storage/prune", {"confirm": True}),
            ("GET", "/api/personal-ai", None),
            ("POST", "/api/storage/preview", {"mind": "m7", "archive": "a.sqlite3"}),
        ])
        self.assertEqual(self.hub.calls[0][3].get("x-control-room-client"),
                         self.client_marker)                      # writes carry the marker
        self.assertEqual([(entry["operation"], entry["ok"]) for entry in self.history()],
                         [("backup", True), ("prune", True), ("previewRestore", True)])

    def test_unconfirmed_operations_are_refused_before_mercury(self):
        for name, payload in (("prune", {}), ("restore", {"mind": "m1"}),
                              ("quickload", {"confirm": False})):
            with self.assertRaises(InputError) as caught:
                self.targets.operation("mercury", name, payload)
            self.assertEqual(str(caught.exception), CONFIRMED[name])
        self.assertEqual(self.hub.calls, [])                      # nothing crossed the wire
        self.assertEqual(self.history(), [])

    def test_revocation_closes_the_gate_fail_closed(self):
        self.hub.plan[("GET", "/api/storage/backups")] = deque([(200, {"policy": {}})])
        self.targets.operation("mercury", "status", {})
        self.registry.revoke("mercury")
        with self.assertRaises(TargetUnavailable) as caught:
            self.targets.operation("mercury", "status", {})
        self.assertIn("revoked or spent", str(caught.exception))
        self.assertEqual(len(self.hub.calls), 1)                  # the revoked gate never reached Mercury

    def test_a_hub_outage_surfaces_through_both_services_and_recovers(self):
        self.hub.plan[("GET", "/api/storage/backups")] = deque([(200, {"policy": {}})])
        self.hub.outage = True
        with self.assertRaises(TargetUnavailable) as caught:
            self.targets.operation("mercury", "status", {})
        message = str(caught.exception)
        self.assertIn("503", message)                             # Mercury reports the hub outage ...
        self.assertIn("Control Room hub", message)                # ... with its own reason intact
        self.assertEqual([(entry["operation"], entry["ok"]) for entry in self.history()],
                         [("status", False)])
        self.hub.outage = False
        result = self.targets.operation("mercury", "status", {})
        self.assertEqual(result, {"policy": {}})                  # recovery needs no rebinding


if __name__ == "__main__":
    unittest.main()
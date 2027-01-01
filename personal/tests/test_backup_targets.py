"""Tests for centralised backup administration (backup_targets.py).

Manager semantics run against stub Library/registry stand-ins in a tempdir;
the HTTP surface runs through the real Handler on loopback, mirroring the
test_notification_routing.py harness. No test touches the live data root.
"""

from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
import http.client
import json
import tempfile
from pathlib import Path
import threading
import unittest
from types import SimpleNamespace

from app_registry import AppRegistry, ROLES, UnknownApp
from backup_targets import (BackupTargets, CONFIRMED, FILE_NAME, MAX_HISTORY,
                            RETRY_SECONDS, TargetMismatch, TargetUnavailable,
                            UnknownTarget)
from host import Handler
from memories import InputError


BASE = datetime(2027, 1, 1, tzinfo=timezone.utc)
SESSION = "t" * 32


class Clock:
    """A fixed clock the tests advance by hand; injected into the manager."""

    def __init__(self, start=BASE):
        self.value = start

    def __call__(self):
        return self.value


def iso(timestamp):
    return timestamp.isoformat()


def make_library(root, scopes=("mind-a", "mind-b"), active="mind-a"):
    """A stub Library exposing exactly the primitives LocalLibraryAdapter drives.

    ``state`` steers behaviour: shrink/extend ``scopes``, flip ``active``, set
    ``backup_fails`` to make archiving raise. ``calls`` records every primitive.
    """
    calls = []
    state = {"scopes": list(scopes), "active": active, "backup_fails": 0}

    def registered_ids():
        return list(state["scopes"])

    def personal_ai():
        return {"id": state["active"], "name": "A"} if state["active"] else None

    def backup_policy():
        return {"root": str(root / "backups"), "intervalHours": 24, "retention": 7}

    def backup_index(scope=None):
        return {"scope": scope, "archives": []}

    def quicksave_status(scope=None):
        return {"slot": None}

    def store_path(scope):
        return root / "stores" / f"{scope}.db"

    def backup_root():
        return root / "backups"

    def backup_mind(scope, kind="manual"):
        calls.append(("backup", scope, kind))
        if state["backup_fails"]:
            raise OSError("archive volume unavailable")
        folder = root / "backups" / scope
        folder.mkdir(parents=True, exist_ok=True)
        return {"path": str(folder / "snapshot.tar"), "scope": scope}

    def prune_backups(scope, confirm=False):
        calls.append(("prune", scope, confirm))
        return {"pruned": 0, "scope": scope}

    def preview_restore(scope, archive, digest=None):
        calls.append(("preview", scope, archive, digest))
        return {"preview": True, "archive": archive}

    def restore_backup(scope, archive, confirm=False, digest=None):
        calls.append(("restore", scope, archive, confirm, digest))
        return {"restored": True}

    def quicksave_mind(scope=None):
        calls.append(("quicksave", scope))
        return {"saved": True}

    def quickload_mind(scope=None, confirm=False):
        calls.append(("quickload", scope, confirm))
        return {"loaded": True}

    def checkpoint_mind(scope=None, name=None):
        calls.append(("checkpoint", scope, name))
        return {"checkpointed": True, "scope": scope}

    def set_backup_policy(interval_hours=None, retention=None):
        calls.append(("policy", interval_hours, retention))
        return {"intervalHours": interval_hours, "retention": retention}

    library = SimpleNamespace(
        root=str(root), registered_ids=registered_ids, personal_ai=personal_ai,
        backup_policy=backup_policy, backup_index=backup_index,
        quicksave_status=quicksave_status, store_path=store_path,
        backup_root=backup_root, backup_mind=backup_mind, prune_backups=prune_backups,
        preview_restore=preview_restore, restore_backup=restore_backup,
        quicksave_mind=quicksave_mind, quickload_mind=quickload_mind,
        checkpoint_mind=checkpoint_mind, set_backup_policy=set_backup_policy)
    return library, calls, state


def make_registry(endpoint="http://127.0.0.1:9/admin"):
    """A controllable stand-in for AppRegistry with switchable answers."""
    state = {"enrolled": True, "missing": False, "endpoint": endpoint}

    def get(app_id):
        if state["missing"]:
            raise UnknownApp(app_id)
        return {"id": app_id, "name": app_id.title(), "kind": "assistant",
                "endpoint": state["endpoint"]}

    def enrolled(app_id):
        return state["enrolled"]

    return SimpleNamespace(get=get, enrolled=enrolled), state


def mercury_transport(responses=None, record=None):
    """A transport stub: describe answers as Mercury; other paths echo a result.

    ``responses`` maps path -> (status, payload) or the string "down" (which
    raises ConnectionRefusedError); unknown paths answer as an operation echo.
    """
    def transport(url, method, path, payload=None):
        if record is not None:
            record.append((url, method, path, payload))
        if responses is not None and path in responses:
            answer = responses[path]
            if answer == "down":
                raise ConnectionRefusedError(111, "Connection refused")
            return answer
        if path == "/admin/describe":
            return 200, {"service": "mercury", "activeStore": {"root": "/srv/mercury"}}
        return 200, {"result": {"ok": True, "name": payload.get("name") if payload else None}}

    return transport


class QuietHandler(Handler):
    def log_message(self, format, *args):
        pass


class ManagerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.library, self.calls, self.lstate = make_library(self.root)
        self.registry, self.rstate = make_registry()
        self.clock = Clock()
        self.targets = BackupTargets(self.library, self.registry, now=self.clock)

    def rebind(self):
        """A manager over the same persisted state (restart semantics)."""
        return BackupTargets(self.library, self.registry, now=self.clock)

    # -- binding -----------------------------------------------------------------

    def test_bind_describe_and_list(self):
        view = self.targets.bind("vesta", "local", scope="mind-a", interval_hours=24)
        self.assertEqual(view["adapter"], "local")
        self.assertEqual(view["scope"], "mind-a")
        self.assertEqual(view["policy"]["intervalHours"], 24)
        described = self.targets.get("vesta")
        description = described["description"]
        self.assertTrue(description["registered"])
        self.assertTrue(description["activeMind"])
        self.assertEqual(described["target"]["appId"], "vesta")
        listing = self.targets.list()
        self.assertEqual([entry["target"]["appId"] for entry in listing], ["vesta"])

    def test_binding_survives_a_restart(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        revived = self.rebind()
        self.assertEqual(revived.get("vesta")["target"]["scope"], "mind-a")

    def test_bind_requires_registered_app_and_live_enrolment(self):
        self.rstate["missing"] = True
        with self.assertRaises(UnknownApp):
            self.targets.bind("ghost", "local", scope="mind-a")
        self.rstate["missing"] = False
        self.rstate["enrolled"] = False
        with self.assertRaises(TargetUnavailable):
            self.targets.bind("vesta", "local", scope="mind-a")

    def test_bind_rejects_unknown_adapter_scope_and_interval(self):
        with self.assertRaises(InputError):
            self.targets.bind("vesta", "hygieia", scope="mind-a")
        with self.assertRaises(InputError):
            self.targets.bind("vesta", "local", scope="ghost")
        with self.assertRaises(InputError):
            self.targets.bind("vesta", "local", scope="mind-a", interval_hours=8761)
        with self.assertRaises(InputError):
            self.targets.bind("vesta", "local", scope="mind-a", interval_hours=True)

    def test_unbind_unknown_target(self):
        with self.assertRaises(UnknownTarget):
            self.targets.unbind("vesta")

    # -- persisted state validation -------------------------------------------------

    def write_state(self, mutate):
        path = self.root / FILE_NAME
        data = json.loads(path.read_text(encoding="utf-8"))
        mutate(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_corrupt_state_files_fail_the_load(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        for mutate in (
            lambda data: data.update(version=2),
            lambda data: data["targets"]["vesta"].update(adapter="hygieia"),
            lambda data: data["targets"]["vesta"]["policy"].update(intervalHours=True),
            lambda data: data["targets"]["vesta"]["policy"].update(intervalHours=-1),
            lambda data: data["targets"]["vesta"].pop("cursor"),
            lambda data: data["targets"]["vesta"]["cursor"].update(state="sleeping"),
            lambda data: data["targets"]["vesta"]["cursor"].update(lastRun="yesterday"),
            lambda data: data["targets"]["vesta"].update(history=[{"at": "x"}]),
            lambda data: data["targets"]["vesta"].update(
                history=[{"at": iso(BASE), "operation": "backup", "ok": True,
                          "detail": ""}] * 33),
            lambda data: data["targets"]["vesta"].update(destination={"root": "/x"}),
        ):
            self.write_state(mutate)
            with self.assertRaises(ValueError):
                self.rebind()
            (self.root / FILE_NAME).unlink()
            self.targets.bind("vesta", "local", scope="mind-a")

    def test_running_cursor_becomes_interrupted_on_reload(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        self.write_state(lambda data:
                         data["targets"]["vesta"]["cursor"].update(state="running"))
        revived = self.rebind()
        cursor = revived.get("vesta")["target"]["cursor"]
        self.assertEqual(cursor["state"], "interrupted")
        self.assertEqual(cursor["detail"], "Interrupted before completion")

    # -- confirm guards -------------------------------------------------------------

    def test_confirmed_operations_need_explicit_confirmation(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        for name in ("prune", "restore", "quickload"):
            payload = {"archive": "a.tar"} if name == "restore" else {}
            with self.assertRaises(InputError) as caught:
                self.targets.operation("vesta", name, dict(payload))
            self.assertIn(CONFIRMED[name], str(caught.exception))
            for wrong in (False, "yes", 1):
                with self.assertRaises(InputError):
                    self.targets.operation("vesta", name, dict(payload, confirm=wrong))
        self.targets.operation("vesta", "prune", {"confirm": True})
        self.assertEqual(self.calls[-1], ("prune", "mind-a", True))

    def test_unconfirmed_operations_do_not_need_confirmation(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        self.targets.operation("vesta", "status", {})
        self.targets.operation("vesta", "quicksave", {})
        self.targets.operation("vesta", "checkpoint", {"name": "c1"})

    def test_unknown_operation_is_refused_by_both_adapters(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        with self.assertRaises(InputError):
            self.targets.operation("vesta", "bogus", {})
        seen = []
        mtargets = BackupTargets(self.library, self.registry, now=self.clock,
                                 transport=mercury_transport(record=seen))
        mtargets.bind("vesta", "mercury")
        with self.assertRaises(InputError):
            mtargets.operation("vesta", "bogus", {})

    # -- revocation and deregistration -------------------------------------------------

    def test_revocation_closes_operations(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        self.rstate["enrolled"] = False
        with self.assertRaises(TargetUnavailable):
            self.targets.operation("vesta", "status", {})

    def test_deregistration_surfaces_as_unknown_app(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        self.rstate["missing"] = True
        with self.assertRaises(UnknownApp):
            self.targets.operation("vesta", "status", {})

    # -- history and destination --------------------------------------------------------

    def test_history_is_bounded_and_keeps_the_newest(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        for _ in range(MAX_HISTORY + 3):
            self.targets.operation("vesta", "quicksave", {})
        history = self.targets.get("vesta")["target"]["history"]
        self.assertEqual(len(history), MAX_HISTORY)
        self.assertTrue(all(entry["operation"] == "quicksave" and entry["ok"]
                            for entry in history))

    def test_failed_operations_record_a_history_entry(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        self.lstate["backup_fails"] = 1
        with self.assertRaises(OSError):
            self.targets.operation("vesta", "backup", {})
        history = self.targets.get("vesta")["target"]["history"]
        self.assertEqual(len(history), 1)
        entry = history[0]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["operation"], "backup")
        self.assertIn("archive volume unavailable", entry["detail"])

    def test_local_backup_records_the_destination(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        result = self.targets.operation("vesta", "backup", {"kind": "manual"})
        self.assertEqual(Path(result["path"]).parent, self.root / "backups" / "mind-a")
        destination = self.targets.get("vesta")["target"]["destination"]
        self.assertEqual(destination, {"root": str(self.root / "backups"),
                                       "folder": str(self.root / "backups" / "mind-a")})

    def test_retired_scope_mismatches_and_never_redirects(self):
        self.targets.bind("vesta", "local", scope="mind-a")
        self.lstate["scopes"] = ["mind-b"]
        with self.assertRaises(TargetMismatch):
            self.targets.operation("vesta", "status", {})
        described = self.targets.get("vesta")
        self.assertFalse(described["description"]["registered"])
        self.assertNotIn("storePath", described["description"])
        history = described["target"]["history"]
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["ok"])

    # -- mercury adapter ---------------------------------------------------------------

    def test_mercury_describe_reports_the_active_store(self):
        seen = []
        mtargets = BackupTargets(self.library, self.registry, now=self.clock,
                                 transport=mercury_transport(record=seen))
        mtargets.bind("vesta", "mercury")
        described = mtargets.get("vesta")
        self.assertEqual(described["description"]["adapter"], "mercury")
        self.assertEqual(described["description"]["activeStore"], {"root": "/srv/mercury"})
        result = mtargets.operation("vesta", "status", {})
        self.assertTrue(result["ok"])
        self.assertEqual(seen[-1][:3], ("http://127.0.0.1:9/admin", "POST", "/admin/operations"))

    def test_mercury_endpoint_comes_from_the_registration(self):
        seen = []
        mtargets = BackupTargets(self.library, self.registry, now=self.clock,
                                 transport=mercury_transport(record=seen))
        mtargets.bind("vesta", "mercury")
        self.rstate["endpoint"] = "http://127.0.0.1:10/admin"
        mtargets.operation("vesta", "status", {})
        self.assertEqual(seen[-1][0], "http://127.0.0.1:10/admin")

    def test_mercury_service_mismatch_is_reported_not_followed(self):
        mismatched = mercury_transport(responses={
            "/admin/describe": (200, {"service": "other"}),
            "/admin/operations": (200, {"service": "other"}),
        })
        mtargets = BackupTargets(self.library, self.registry, now=self.clock,
                                 transport=mismatched)
        mtargets.bind("vesta", "mercury")
        described = mtargets.get("vesta")
        self.assertIn("unavailable", described)
        self.assertIn("not 'mercury'", described["unavailable"])
        with self.assertRaises(TargetMismatch):
            mtargets.operation("vesta", "status", {})

    def test_mercury_unreachable_is_reported_not_raised_away(self):
        down = mercury_transport(responses={"/admin/describe": "down",
                                            "/admin/operations": "down"})
        mtargets = BackupTargets(self.library, self.registry, now=self.clock, transport=down)
        mtargets.bind("vesta", "mercury")
        described = mtargets.get("vesta")
        self.assertIn("unavailable", described)
        self.assertIn("did not answer", described["unavailable"])
        with self.assertRaises(TargetUnavailable):
            mtargets.operation("vesta", "status", {})

    def test_mercury_refusal_status_becomes_unavailable(self):
        refusing = mercury_transport(responses={
            "/admin/operations": (503, {"error": {"message": "store cold"}})})
        mtargets = BackupTargets(self.library, self.registry, now=self.clock, transport=refusing)
        mtargets.bind("vesta", "mercury")
        with self.assertRaises(TargetUnavailable) as caught:
            mtargets.operation("vesta", "status", {})
        self.assertIn("store cold", str(caught.exception))

    def test_mercury_without_an_endpoint_is_unavailable(self):
        empty, _ = make_registry(endpoint="")
        mtargets = BackupTargets(self.library, empty, now=self.clock,
                                 transport=mercury_transport())
        mtargets.bind("vesta", "mercury")
        described = mtargets.get("vesta")
        self.assertIn("unavailable", described)
        with self.assertRaises(TargetUnavailable):
            mtargets.operation("vesta", "status", {})

    # -- scheduling ----------------------------------------------------------------------

    def test_tick_reseeds_changed_intervals_and_sweeps_when_due(self):
        self.targets.bind("vesta", "local", scope="mind-a", interval_hours=24)
        self.targets.tick()
        cursor = self.targets.get("vesta")["target"]["cursor"]
        self.assertEqual(cursor["interval"], 24)
        self.assertEqual(cursor["nextDue"], iso(BASE + timedelta(hours=24)))
        self.clock.value = BASE + timedelta(hours=24)
        self.targets.tick()
        cursor = self.targets.get("vesta")["target"]["cursor"]
        self.assertEqual(cursor["state"], "complete")
        self.assertEqual(cursor["lastRun"], iso(BASE + timedelta(hours=24)))
        self.assertIn(("backup", "mind-a", "scheduled"), self.calls)

    def test_a_failed_sweep_retries_after_the_retry_window(self):
        self.targets.bind("vesta", "local", scope="mind-a", interval_hours=1)
        self.lstate["backup_fails"] = 1
        self.targets.tick()               # seeds nextDue at BASE + 1h, no sweep yet
        self.clock.value = BASE + timedelta(hours=1)
        self.targets.tick()               # sweeps, fails, sets error + retryAt
        cursor = self.targets.get("vesta")["target"]["cursor"]
        self.assertEqual(cursor["state"], "error")
        self.assertIn("archive volume unavailable", cursor["lastError"])
        self.assertEqual(cursor["retryAt"],
                         iso(BASE + timedelta(hours=1, seconds=RETRY_SECONDS)))

    def test_zero_interval_targets_never_come_due(self):
        self.targets.bind("vesta", "local", scope="mind-a", interval_hours=0)
        self.clock.value = BASE + timedelta(days=30)
        self.targets.tick()
        cursor = self.targets.get("vesta")["target"]["cursor"]
        self.assertEqual(cursor["state"], "idle")
        self.assertIsNone(cursor["nextDue"])


class RouteTests(unittest.TestCase):
    """The HTTP surface through the real Handler on loopback."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.library, self.calls, self.lstate = make_library(self.root)
        self.registry = AppRegistry(self.root, now=lambda: self.clock.value.timestamp())
        self.secrets = {}
        for app_id in ("mercury", "sentinel"):
            _record, issued = self.registry.enroll(app_id, list(ROLES))
            self.secrets[app_id] = issued
        self.registry.register("mercury", self.secrets["mercury"], name="Mercury",
                               kind="assistant", endpoint="http://127.0.0.1:9/admin")
        self.registry.register("sentinel", self.secrets["sentinel"], name="Sentinel",
                               kind="assistant", endpoint="http://127.0.0.1:9/admin")
        self.transport_calls = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        server.expected_host = f"127.0.0.1:{server.server_address[1]}"
        server.pairing = SimpleNamespace(cookie_name="cr_session", session=SESSION,
                                         host="127.0.0.1")
        server.app_registry = self.registry
        server.backup_targets = BackupTargets(
            self.library, self.registry, now=self.clock,
            transport=mercury_transport(record=self.transport_calls))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(self.stop, server)
        self.server = server

    def stop(self, server):
        server.backup_targets.close()
        server.shutdown()
        server.server_close()

    def call(self, method, path, body=None, session=True, app=False):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=5)
        headers = {}
        if session:
            headers["Cookie"] = f"cr_session={SESSION}"
        if app:
            headers["X-App-Id"] = "mercury"
            headers["X-App-Secret"] = self.secrets["mercury"]
        payload = body
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        return response.status, (json.loads(raw) if raw else None)

    def bind_local(self):
        status, body = self.call("POST", "/api/targets",
                                 {"appId": "mercury", "adapter": "local", "scope": "mind-a"})
        self.assertEqual(status, 200, body)
        return body["target"]

    # -- the operator plane alone ---------------------------------------------------------

    def test_every_target_route_requires_the_operator_session(self):
        requests = (
            ("GET", "/api/targets", None),
            ("POST", "/api/targets", {"appId": "x", "adapter": "local"}),
            ("GET", "/api/targets/mercury", None),
            ("DELETE", "/api/targets/mercury", None),
            ("POST", "/api/targets/mercury/operations", {"name": "status"}),
        )
        for method, path, body in requests:
            status, payload = self.call(method, path, body=body, session=False)
            self.assertEqual(status, 401, (method, path, payload))
            self.assertIn("Sign in", payload["error"])
        # An app credential never administers targets.
        status, payload = self.call("GET", "/api/targets", session=False, app=True)
        self.assertEqual(status, 401, payload)

    # -- binding lifecycle -------------------------------------------------------------------

    def test_bind_list_describe_unbind_flow(self):
        target = self.bind_local()
        self.assertEqual(target["policy"]["intervalHours"], 0)
        status, body = self.call("GET", "/api/targets")
        self.assertEqual(status, 200)
        self.assertEqual([entry["target"]["appId"] for entry in body["targets"]], ["mercury"])
        self.assertTrue(body["targets"][0]["description"]["registered"])
        status, body = self.call("GET", "/api/targets/mercury")
        self.assertEqual(status, 200)
        self.assertEqual(body["target"]["scope"], "mind-a")
        status, body = self.call("DELETE", "/api/targets/mercury")
        self.assertEqual((status, body), (200, {"unbound": "mercury"}))
        status, body = self.call("GET", "/api/targets/mercury")
        self.assertEqual(status, 404)
        self.assertIn("No backup target", body["error"])

    def test_bind_validation_errors(self):
        status, body = self.call("POST", "/api/targets",
                                 {"appId": "mercury", "adapter": "hygieia"})
        self.assertEqual(status, 400)
        self.assertIn("Unknown backup adapter", body["error"])
        status, body = self.call("POST", "/api/targets",
                                 {"appId": "mercury", "adapter": "local", "scope": "ghost"})
        self.assertEqual(status, 400)
        self.assertIn("registered mind", body["error"])
        status, _ = self.call("POST", "/api/targets",
                              {"appId": "mercury", "adapter": "local", "intervalHours": -5})
        self.assertEqual(status, 400)
        status, _ = self.call("POST", "/api/targets", {"adapter": "local"})
        self.assertEqual(status, 400)

    def test_unknown_app_binding_is_404(self):
        status, body = self.call("POST", "/api/targets",
                                 {"appId": "ghost", "adapter": "local", "scope": "mind-a"})
        self.assertEqual(status, 404)
        self.assertIn("No registered application", body["error"])

    def test_method_dispatch(self):
        status, body = self.call("PUT", "/api/targets")
        self.assertEqual(status, 405)
        self.assertIn("GET or POST /api/targets", body["error"])
        self.bind_local()
        status, body = self.call("GET", "/api/targets/mercury/operations")
        self.assertEqual(status, 405)
        self.assertIn("POST /api/targets/mercury/operations", body["error"])

    # -- operations over HTTP ------------------------------------------------------------------

    def test_operation_results_and_confirm_guards(self):
        self.bind_local()
        status, body = self.call("POST", "/api/targets/mercury/operations", {"name": "quicksave"})
        self.assertEqual((status, body), (200, {"result": {"saved": True}}))
        status, body = self.call("POST", "/api/targets/mercury/operations", {"name": "prune"})
        self.assertEqual(status, 400)
        self.assertIn(CONFIRMED["prune"], body["error"])
        status, body = self.call("POST", "/api/targets/mercury/operations",
                                 {"name": "prune", "payload": {"confirm": True}})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["pruned"], 0)
        status, body = self.call("POST", "/api/targets/mercury/operations", {"name": "bogus"})
        self.assertEqual(status, 400)
        self.assertIn("Unknown backup operation", body["error"])
        status, body = self.call("POST", "/api/targets/ghost/operations", {"name": "status"})
        self.assertEqual(status, 404)

    def test_revocation_closes_the_http_plane(self):
        self.bind_local()
        self.registry.revoke("mercury")
        status, body = self.call("POST", "/api/targets/mercury/operations", {"name": "status"})
        self.assertEqual(status, 503)
        self.assertIn("revoked or spent", body["error"])
        # The description still renders; its actions stay disabled.
        status, body = self.call("GET", "/api/targets/mercury")
        self.assertEqual(status, 200)
        self.assertEqual(body["target"]["appId"], "mercury")

    def test_deregistration_surfaces_as_404(self):
        self.bind_local()
        self.registry.deregister("mercury", self.secrets["mercury"])
        status, body = self.call("POST", "/api/targets/mercury/operations", {"name": "status"})
        self.assertEqual(status, 404)
        self.assertIn("No registered application", body["error"])

    def test_mercury_target_serves_over_the_transport(self):
        status, body = self.call("POST", "/api/targets",
                                 {"appId": "sentinel", "adapter": "mercury"})
        self.assertEqual(status, 200, body)
        status, body = self.call("GET", "/api/targets/sentinel")
        self.assertEqual(status, 200)
        self.assertEqual(body["description"]["adapter"], "mercury")
        self.assertEqual(body["description"]["activeStore"], {"root": "/srv/mercury"})
        status, body = self.call("POST", "/api/targets/sentinel/operations", {"name": "status"})
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["ok"])
        self.assertEqual(self.transport_calls[-1][:3],
                         ("http://127.0.0.1:9/admin", "POST", "/admin/operations"))

    def test_mercury_mismatch_is_409_over_http(self):
        self.call("POST", "/api/targets", {"appId": "sentinel", "adapter": "mercury"})
        # Replace the manager's transport with a mismatching one.
        self.server.backup_targets._transport = mercury_transport(responses={
            "/admin/describe": (200, {"service": "other"}),
            "/admin/operations": (200, {"service": "other"})})
        status, body = self.call("POST", "/api/targets/sentinel/operations", {"name": "status"})
        self.assertEqual(status, 409)
        self.assertIn("not 'mercury'", body["error"])


if __name__ == "__main__":
    unittest.main()
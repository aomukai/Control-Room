"""Notification routing: Hygieia health events, Mercury delivery, durable local retry.

Unit tests drive ``NotificationRouter`` directly with an injected clock, fake
bridges and a fake desktop notifier; HTTP tests drive the real host dispatch over
loopback with the same harness style as ``test_app_registry.py`` (ThreadingHTTPServer
on port 0, a quiet handler, a SimpleNamespace server). No real notify-send, no
subprocesses and no real Mercury: every delivery is a fake the tests steer.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from http.server import ThreadingHTTPServer

from app_registry import ROLES, AppRegistry
from host import Handler
from memories import InputError
from notification_routing import (FILE_NAME, MAX_STORED, TEMPLATES, URGENCY,
                                  NotificationRouter, UnknownAlert)

BASE = 1_700_000_000.0
SECRET = "correct-horse-battery"
OTHER_SECRET = "a-different-secret-9"


class Clock:
    """A fixed clock the tests advance by hand; injected into both stores."""

    def __init__(self, start=BASE):
        self.value = start

    def __call__(self):
        return self.value


def iso(seconds):
    """The router's own timestamp format, for asserting scheduled times."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class FakeBridge:
    """A delivery bridge the tests steer: it raises while ``failures`` remains, then succeeds.

    ``truthy=False`` makes every successful call return nothing, which the router
    treats as a failure — the "Mercury answers nothing" fallback path. Each call
    receives one strict event dict; ``events`` records them in order.
    """

    def __init__(self, failures=0, truthy=True):
        self.events = []
        self.failures = failures
        self.truthy = truthy

    def deliver(self, event):
        self.events.append(event)
        if self.failures > 0:
            self.failures -= 1
            raise OSError("bridge unreachable")
        return self.truthy


class FakeNotifier:
    """A desktop notifier the tests observe; ``result`` controls what it answers."""

    def __init__(self, result=True):
        self.calls = []
        self.result = result

    def notify(self, event_id, body, *, title="Control Room", urgency="normal"):
        self.calls.append((event_id, body, title, urgency))
        return self.result


def stored_alert(**overrides):
    """One valid stored alert, for corrupt-store fixtures."""
    record = {
        "id": "evt-1", "type": "health-check", "severity": "yellow", "reportId": "r1",
        "message": TEMPLATES["yellow"], "createdAt": iso(BASE), "attempts": 0,
        "nextAttemptAt": iso(BASE), "status": "pending", "deliveredAt": None,
        "via": None, "lastError": None, "ackedAt": None,
        "complete": True, "localNotifiedAt": None,
    }
    record.update(overrides)
    return record


class QuietHandler(Handler):
    def log_message(self, format, *args):
        pass


class NotificationRouterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.bridge = FakeBridge()
        self.router = self.make_router(self.bridge)

    def make_router(self, bridge, **kwargs):
        kwargs.setdefault("now", self.clock)
        return NotificationRouter(self.root, bridge=bridge, **kwargs)

    def ingest(self, event_id="evt-1", type_="health-check", severity="yellow",
               report_id="report-42", complete=True):
        return self.router.ingest(event_id, type_, severity, report_id, complete)

    def test_templates_and_urgency_are_exact_per_severity(self):
        for severity in ("green", "yellow", "red"):
            alert, duplicate = self.ingest(event_id=f"evt-{severity}", severity=severity)
            self.assertFalse(duplicate)
            self.assertEqual(alert["message"], TEMPLATES[severity])
            self.assertEqual(alert["status"], "delivered")
            self.assertEqual(alert["via"], "mercury")
        self.assertEqual(self.bridge.events, [
            {"eventId": f"evt-{severity}", "type": "health-check", "severity": severity,
             "reportId": "report-42", "complete": True}
            for severity in ("green", "yellow", "red")
        ])

    def test_strict_validation_refuses_every_bad_field(self):
        for value in ("Upper", "_leading-dash", "a" * 65, "", "has space"):
            with self.assertRaises(InputError):
                self.ingest(event_id=value)
        with self.assertRaises(InputError):
            self.router.ingest("evt-ok", "Health Check!", "yellow", "r1", True)
        for severity in ("blue", "", "GREEN", None):
            with self.assertRaises(InputError):
                self.ingest(severity=severity)
        for report_id in ("has space", "", "x" * 129, 42, None):
            with self.assertRaises(InputError):
                self.router.ingest("evt-ok", "health-check", "yellow", report_id, True)
        for complete in ("yes", 1, 0, None):
            with self.assertRaises(InputError):
                self.router.ingest("evt-ok", "health-check", "yellow", "r1", complete)
        self.assertEqual(self.bridge.events, [])   # nothing stored, nothing delivered
        self.assertEqual(self.router.list(), [])

    def test_an_incomplete_check_can_never_be_green(self):
        with self.assertRaises(InputError) as caught:
            self.ingest(complete=False, severity="green")
        self.assertEqual(str(caught.exception),
                         "An incomplete health check cannot be green; send yellow or red.")

    def test_stored_alerts_carry_the_complete_flag_and_a_clear_local_stamp(self):
        alert, _ = self.ingest(complete=False)
        self.assertIs(alert["complete"], False)
        self.assertIsNone(alert["localNotifiedAt"])

    def test_resubmitting_an_id_returns_the_stored_alert_untouched(self):
        first, duplicate = self.ingest(event_id="evt-9", severity="yellow")
        second, duplicate_again = self.ingest(event_id="evt-9", severity="red", report_id="other")
        self.assertFalse(duplicate)
        self.assertTrue(duplicate_again)
        self.assertEqual(first, second)
        self.assertEqual(second["message"], TEMPLATES["yellow"])
        self.assertEqual(len(self.bridge.events), 1)   # no redelivery

    def test_bridge_failure_keeps_pending_with_bounded_backoff(self):
        bridge = FakeBridge(failures=10 ** 9)   # never succeeds within this test
        router = self.make_router(bridge, backoff_base=10, backoff_cap=60)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual((alert["status"], alert["via"], alert["attempts"]), ("pending", "local", 1))
        self.assertIn("OSError", alert["lastError"])
        self.assertEqual(alert["nextAttemptAt"], iso(BASE + 10))
        # The due delays grow as base * 2**(attempts-1) and then stay capped.
        for attempts, due in ((2, 10), (3, 20), (4, 40), (5, 60)):
            self.clock.value += due
            router.pump()
            alert = router.get("evt-1")
            self.assertEqual(alert["attempts"], attempts)
            self.assertEqual(alert["status"], "pending")
            self.assertIsNone(alert["deliveredAt"])
            scheduled = min(60, 10 * 2 ** (attempts - 1))
            self.assertEqual(alert["nextAttemptAt"], iso(self.clock.value + scheduled))
        # Attempt 5's formula would give 160s; the cap holds it at 60s.
        self.assertEqual(alert["nextAttemptAt"], iso(self.clock.value + 60))
        self.assertEqual(len(bridge.events), 5)

    def test_a_bridge_that_returns_nothing_is_also_a_failure(self):
        router = self.make_router(FakeBridge(truthy=False))
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["lastError"], "The notification bridge returned no confirmation.")

    def test_a_host_without_a_bridge_stays_pending_with_an_error(self):
        router = self.make_router(None)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["via"], "local")
        self.assertEqual(alert["lastError"], "No notification bridge is configured for this host.")

    def test_a_failed_delivery_fires_one_local_alert_and_never_repeats_it(self):
        bridge = FakeBridge(failures=10 ** 9)
        notifier = FakeNotifier()
        router = self.make_router(bridge, notifier=notifier, backoff_base=10)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual((alert["status"], alert["via"]), ("pending", "local"))
        self.assertEqual(len(notifier.calls), 1)
        event_id, body, title, urgency = notifier.calls[0]
        self.assertEqual(event_id, "notification-routing:evt-1")
        self.assertEqual(body, TEMPLATES["yellow"])
        self.assertEqual(title, "Hygieia health check")
        self.assertEqual(urgency, URGENCY["yellow"])
        # The durable flag is stamped; every retry stays silent.
        alert = router.get("evt-1")
        self.assertEqual(alert["localNotifiedAt"], iso(BASE))
        for attempts in (2, 3):
            self.clock.value += 10 * 2 ** (attempts - 1)
            router.pump()
            alert = router.get("evt-1")
            self.assertEqual(alert["status"], "pending")
            self.assertEqual(alert["attempts"], attempts)
            self.assertEqual(len(notifier.calls), 1)

    def test_a_restart_does_not_repeat_the_local_alert(self):
        bridge = FakeBridge(failures=5)
        first_notifier = FakeNotifier()
        router = self.make_router(bridge, notifier=first_notifier, backoff_base=10)
        router.ingest("evt-9", "health-check", "yellow", "r9", True)
        self.assertEqual(len(first_notifier.calls), 1)
        # A fresh process: a brand-new notifier over the same durable store.
        restarted_bridge = FakeBridge(failures=0)
        restarted_notifier = FakeNotifier()
        restarted = self.make_router(restarted_bridge, notifier=restarted_notifier, backoff_base=10)
        self.clock.value += 10
        restarted.pump()
        alert = restarted.get("evt-9")
        self.assertEqual((alert["status"], alert["via"]), ("delivered", "mercury"))
        self.assertIsNotNone(alert["localNotifiedAt"])   # the durable stamp survives
        self.assertEqual(restarted_notifier.calls, [])   # and the restart stays silent

    def test_an_inert_notifier_leaves_the_alert_pending_for_a_later_attempt(self):
        bridge = FakeBridge(failures=10 ** 9)
        notifier = FakeNotifier(result=False)   # mode off / no desktop session: refuses
        router = self.make_router(bridge, notifier=notifier, backoff_base=10)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual(alert["status"], "pending")
        self.assertIsNone(alert["localNotifiedAt"])       # nothing fired: no stamp
        self.assertIn("OSError", alert["lastError"])      # the retry picture is intact
        self.assertEqual(len(notifier.calls), 1)
        notifier.result = True                           # a desktop session appears
        self.clock.value += 10
        router.pump()
        alert = router.get("evt-1")
        self.assertEqual(alert["status"], "pending")     # still retrying Mercury
        self.assertEqual(len(notifier.calls), 2)         # the alert may now fire
        self.assertEqual(alert["localNotifiedAt"], iso(self.clock.value))

    def test_a_host_without_a_bridge_still_fires_the_local_alert_when_wired(self):
        notifier = FakeNotifier()
        router = self.make_router(None, notifier=notifier)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual((alert["status"], alert["via"]), ("pending", "local"))
        self.assertEqual(alert["lastError"], "No notification bridge is configured for this host.")
        self.assertEqual(len(notifier.calls), 1)
        self.assertEqual(notifier.calls[0][0], "notification-routing:evt-1")

    def test_a_raising_notifier_never_breaks_the_pump(self):
        class RaisingNotifier:
            def notify(self, *args, **kwargs):
                raise RuntimeError("no dbus")

        bridge = FakeBridge(failures=3)
        router = self.make_router(bridge, notifier=RaisingNotifier(), backoff_base=10)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual(alert["status"], "pending")
        self.assertIsNone(alert["localNotifiedAt"])
        self.clock.value += 10
        router.pump()
        self.assertEqual(router.get("evt-1")["attempts"], 2)   # retries unaffected

    def test_pump_retries_after_an_outage_and_delivers_via_mercury(self):
        bridge = FakeBridge(failures=1)
        router = self.make_router(bridge, backoff_base=10)
        alert, _ = router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.assertEqual(alert["status"], "pending")
        self.clock.value += 10
        router.pump()
        alert = router.get("evt-1")
        self.assertEqual(alert["status"], "delivered")
        self.assertEqual(alert["via"], "mercury")
        self.assertEqual(alert["deliveredAt"], iso(self.clock.value))
        self.assertIsNone(alert["lastError"])
        self.assertIsNone(alert["nextAttemptAt"])
        self.assertEqual(len(bridge.events), 2)

    def test_expiry_ends_retrying_without_deleting_the_record(self):
        bridge = FakeBridge(failures=10 ** 9)
        router = self.make_router(bridge, backoff_base=10, max_age=3600)
        router.ingest("evt-1", "health-check", "yellow", "r1", True)
        self.clock.value += 3601
        router.pump()
        alert = router.get("evt-1")
        self.assertEqual(alert["status"], "expired")
        self.assertIsNone(alert["nextAttemptAt"])
        # Even a healthy bridge does not revive an expired alert.
        bridge.failures = 0
        router.pump()
        self.assertEqual(router.get("evt-1")["status"], "expired")
        self.assertEqual(len(bridge.events), 1)   # only the original attempt

    def test_a_restart_resumes_pending_work_and_dedupe(self):
        bridge = FakeBridge(failures=5)
        router = self.make_router(bridge, backoff_base=10)
        router.ingest("evt-9", "health-check", "yellow", "r9", True)
        # A fresh router over the same root: exactly what a restart does.
        restarted_bridge = FakeBridge(failures=0)
        restarted = self.make_router(restarted_bridge, backoff_base=10)
        alert = restarted.get("evt-9")
        self.assertEqual(alert["status"], "pending")
        self.assertEqual(alert["attempts"], 1)
        duplicate_alert, duplicate = restarted.ingest("evt-9", "health-check", "red", "r9", True)
        self.assertTrue(duplicate)
        self.assertEqual(duplicate_alert["message"], TEMPLATES["yellow"])   # record unchanged
        self.clock.value += 10
        restarted.pump()
        alert = restarted.get("evt-9")
        self.assertEqual((alert["status"], alert["via"]), ("delivered", "mercury"))

    def test_ack_is_idempotent_and_unknown_ids_fail(self):
        alert, _ = self.ingest("evt-1")
        self.assertEqual(alert["status"], "delivered")   # the default bridge succeeds
        acked = self.router.ack("evt-1")
        self.assertEqual(acked["status"], "acked")
        self.assertEqual(acked["ackedAt"], iso(BASE))
        self.clock.value += 100
        again = self.router.ack("evt-1")
        self.assertEqual(again["status"], "acked")
        self.assertEqual(again["ackedAt"], iso(BASE))   # a re-ack does not re-stamp
        with self.assertRaises(UnknownAlert):
            self.router.ack("no-such-alert")

    def test_pruning_keeps_the_newest_terminal_alerts(self):
        count = MAX_STORED + 5            # 517 deliveries; only the newest 512 may remain
        for index in range(count):
            self.router.ingest(f"evt-{index:04d}", "health-check", "yellow", f"r{index}", True)
            self.clock.value += 1         # distinct creation times, oldest first
        stored = self.router.list()
        self.assertEqual(len(stored), MAX_STORED)
        self.assertEqual([alert["id"] for alert in stored],
                         [f"evt-{index:04d}" for index in range(5, count)])

    def test_a_corrupt_store_fails_loudly(self):
        (self.root / FILE_NAME).write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            NotificationRouter(self.root, now=self.clock)

        def load(alerts, version=1):
            (self.root / FILE_NAME).write_text(
                json.dumps({"version": version, "alerts": alerts}), encoding="utf-8")
            return NotificationRouter(self.root, now=self.clock)

        with self.assertRaises(ValueError):
            load({}, version=2)
        with self.assertRaises(ValueError):
            load([], version=1)
        with self.assertRaises(ValueError):
            load({"EVT-1": stored_alert()})               # the key is not a lowercase slug
        for mutation in ({"severity": "blue"}, {"status": "shipped"}, {"attempts": "-1"},
                         {"via": "carrier-pigeon"}, {"createdAt": "not-a-date"},
                         {"id": "evt-2"}, {"message": 7}, {"unexpected": True},
                         {"complete": "yes"}, {"localNotifiedAt": "not-a-date"}):
            with self.assertRaises(ValueError):
                load({"evt-1": stored_alert(**mutation)})
        # A terminal alert with nothing left to schedule loads cleanly.
        load({"evt-1": stored_alert(status="delivered", deliveredAt=iso(BASE), nextAttemptAt=None)})

    def test_the_sweeper_retries_without_any_request_traffic(self):
        bridge = FakeBridge(failures=1)
        router = NotificationRouter(self.root, bridge=bridge, sweeper_interval=0.05,
                                    backoff_base=0.02)   # real time: the backoff is short
        self.addCleanup(router.stop)
        router.start()
        router.ingest("evt-1", "health-check", "red", "r1", True)
        deadline = time.time() + 5
        while time.time() < deadline and router.get("evt-1")["status"] != "delivered":
            time.sleep(0.02)
        alert = router.get("evt-1")
        self.assertEqual(alert["status"], "delivered")
        self.assertEqual(alert["via"], "mercury")
        self.assertEqual(len(bridge.events), 2)


class NotificationRoutes(unittest.TestCase):
    SESSION = "t" * 32

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.server = self.serve()
        self.addCleanup(self.stop, self.server)
        # The operator approved both apps; Hygieia deliberately lacks the notify role.
        self.secrets = {}
        for app_id, roles in (("mercury", list(ROLES)), ("hygieia", ["metadata", "availability"])):
            _record, issued = self.server.app_registry.enroll(app_id, roles)
            self.secrets[app_id] = issued
        self.server.app_registry.register("mercury", self.secrets["mercury"], name="Mercury",
                                          kind="assistant")
        self.server.app_registry.register("hygieia", self.secrets["hygieia"], name="Hygieia",
                                          kind="monitor")

    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        server.expected_host = f"127.0.0.1:{server.server_address[1]}"
        server.pairing = SimpleNamespace(cookie_name="cr_session", session=self.SESSION,
                                         host="127.0.0.1")
        server.app_registry = AppRegistry(self.root, now=self.clock)
        server.notification_router = NotificationRouter(self.root, now=self.clock,
                                                        bridge=FakeBridge())
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def stop(self, server):
        server.shutdown()
        server.server_close()

    def call(self, method, path, app=None, body=None, session=False, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        request_headers = dict(headers or {})
        if session:
            request_headers["Cookie"] = f"cr_session={self.SESSION}"
        if app is not None:
            request_headers["X-App-Id"], request_headers["X-App-Secret"] = app
        payload = body
        if body is not None and not isinstance(body, (str, bytes)):
            payload = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        return response.status, (json.loads(raw) if raw else None)

    def event(self, **overrides):
        body = {"id": "evt-http-1", "type": "health-check", "severity": "yellow",
                "reportId": "report-http", "complete": True}
        body.update(overrides)
        return body

    def post_event(self, app=None, **overrides):
        if app is None:
            app = ("mercury", self.secrets["mercury"])   # the producing app presents its own credential
        return self.call("POST", "/api/notifications/events", app=app, body=self.event(**overrides))

    def test_ingest_auth_matrix(self):
        # No credentials at all — and the operator session alone cannot ingest.
        status, _ = self.call("POST", "/api/notifications/events", body=self.event(id="evt-a"))
        self.assertEqual(status, 401)
        status, _ = self.call("POST", "/api/notifications/events", session=True,
                              body=self.event(id="evt-b"))
        self.assertEqual(status, 401)
        # Half a credential pair.
        status, body = self.call("POST", "/api/notifications/events",
                                 headers={"X-App-Id": "mercury"}, body=self.event(id="evt-c"))
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "Send both X-App-Id and X-App-Secret headers.")
        # A registered id with the wrong secret.
        status, body = self.call("POST", "/api/notifications/events", app=("mercury", OTHER_SECRET),
                                 body=self.event(id="evt-d"))
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "The app credential does not match this registration.")
        # An id nobody registered.
        status, body = self.call("POST", "/api/notifications/events", app=("nobody", SECRET),
                                 body=self.event(id="evt-e"))
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "No registered application with id 'nobody'.")
        # Enrolled and registered, but without the notify role.
        status, body = self.call("POST", "/api/notifications/events", app=("hygieia", self.secrets["hygieia"]),
                                 body=self.event(id="evt-f"))
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "The enrolment for 'hygieia' does not grant the notify role.")
        # The producing app with its own credential and the notify role.
        status, body = self.post_event(id="evt-g")
        self.assertEqual(status, 201)
        self.assertFalse(body["duplicate"])

    def test_strict_body_validation_over_http(self):
        status, _ = self.call("POST", "/api/notifications/events", app=("mercury", self.secrets["mercury"]),
                              body={"id": "evt-v1", "type": "health-check", "severity": "yellow",
                                    "reportId": "r"})               # missing complete
        self.assertEqual(status, 400)
        status, _ = self.post_event(id="evt-v2", note="extra")      # an unexpected key
        self.assertEqual(status, 400)
        status, body = self.post_event(id="evt-v3", complete="yes")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "Send complete as true or false.")
        status, body = self.post_event(id="evt-v4", severity="blue")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "Send severity as one of: green, yellow, red.")
        status, _ = self.post_event(id="Event-V5")                  # an id that is not a slug
        self.assertEqual(status, 400)
        status, body = self.post_event(id="evt-v6", reportId="has space")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "A report id is 1-128 printable ASCII characters with no spaces.")
        status, body = self.post_event(id="evt-v7", severity="green", complete=False)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "An incomplete health check cannot be green; send yellow or red.")

    def test_templates_arrive_over_http(self):
        for severity in ("green", "yellow", "red"):
            status, body = self.post_event(id=f"evt-t-{severity}", severity=severity)
            self.assertEqual(status, 201)
            self.assertEqual(body["alert"]["message"], TEMPLATES[severity])
            self.assertIs(body["alert"]["complete"], True)
            self.assertIsNone(body["alert"]["localNotifiedAt"])

    def test_dedupe_over_http(self):
        status, first = self.post_event(id="evt-dup")
        self.assertEqual((status, first["duplicate"]), (201, False))
        status, second = self.call("POST", "/api/notifications/events", app=("mercury", self.secrets["mercury"]),
                                   body=self.event(id="evt-dup", severity="red", reportId="other"))
        self.assertEqual((status, second["duplicate"]), (200, True))
        self.assertEqual(second["alert"], first["alert"])
        status, listing = self.call("GET", "/api/notifications", session=True)
        self.assertEqual(status, 200)
        self.assertEqual([alert["id"] for alert in listing["alerts"]], ["evt-dup"])
        self.assertEqual(len(self.server.notification_router.bridge.events), 1)

    def test_list_auth(self):
        self.post_event()
        status, body = self.call("GET", "/api/notifications", session=True)
        self.assertEqual((status, len(body["alerts"])), (200, 1))
        status, _ = self.call("GET", "/api/notifications", app=("hygieia", self.secrets["hygieia"]))
        self.assertEqual(status, 200)               # any registered credential may read
        status, body = self.call("GET", "/api/notifications")
        self.assertEqual(status, 401)
        status, _ = self.call("GET", "/api/notifications", app=("mercury", OTHER_SECRET))
        self.assertEqual(status, 401)               # a mismatched credential is not the session

    def test_ack_flow(self):
        self.post_event()
        status, body = self.call("POST", "/api/notifications/evt-http-1/ack", session=True)
        self.assertEqual((status, body), (200, {"acked": "evt-http-1"}))
        status, body = self.call("POST", "/api/notifications/evt-http-1/ack", app=("hygieia", self.secrets["hygieia"]))
        self.assertEqual((status, body), (200, {"acked": "evt-http-1"}))   # idempotent, any credential
        status, body = self.call("POST", "/api/notifications/no-such/ack", session=True)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "No notification with id 'no-such'.")

    def test_method_shapes(self):
        status, body = self.call("GET", "/api/notifications/events", session=True)
        self.assertEqual(status, 405)
        self.assertEqual(body["error"], "Use POST /api/notifications/events for this request.")
        status, _ = self.call("DELETE", "/api/notifications", app=("mercury", self.secrets["mercury"]))
        self.assertEqual(status, 405)
        status, body = self.call("PUT", "/api/notifications/evt-x/ack", session=True)
        self.assertEqual(status, 405)
        self.assertEqual(body["error"], "Use POST /api/notifications/evt-x/ack for this request.")


if __name__ == "__main__":
    unittest.main()
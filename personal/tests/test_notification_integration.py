"""Cross-service integration: CR router -> Mercury proxy -> gateway bridges -> mocked sinks.

The whole notification path runs for real except the two outermost endpoints: a
mocked Discord adapter stands in for the chat sink and a fake desktop notifier
stands in for ``notify-send``. The CR host speaks HTTP to the mercury-next proxy,
the proxy speaks its AF_UNIX control protocol to a gateway ``Bridges``, and the
gateway hands the rendered template straight to the adapter — no model anywhere.

Disposable data only: a temp HOME, state DB and store roots per test. No
production anything, no live credentials. Skipped unless the mercury-next source
tree is present (``MERCURY_NEXT_SRC``, default /home/aomukai/mercury-next/src).

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import asyncio
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from notification_routing import TEMPLATES, URGENCY, MercuryBridge, NotificationRouter

MERCURY_NEXT_SRC = os.environ.get("MERCURY_NEXT_SRC", "/home/aomukai/mercury-next/src")
SECRET = "integration-shared-secret"


class Clock:
    """A fixed clock the tests advance by hand; injected into the router."""

    def __init__(self, start=1_700_000_000.0):
        self.value = start

    def __call__(self):
        return self.value


class FakeDesktopNotifier:
    """Stands in for the freedesktop notifier; records every call, answers ``result``."""

    def __init__(self, result=True):
        self.calls = []
        self.result = result

    def notify(self, event_id, body, *, title="Control Room", urgency="normal"):
        self.calls.append((event_id, body, title, urgency))
        return self.result


class FakeAdapter:
    """A connected Discord stand-in: records sends and answers ``success``."""

    platform = "discord"

    def __init__(self):
        self.sent = []                    # (chat_id, content, metadata) triples
        self.success = True
        self.connected = True

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, content, metadata))
        return SimpleNamespace(success=self.success, message_id="4242",
                               error="" if self.success else "send failed")

    def bind_runner(self, runner):
        """Mercury host binds itself here; the stand-in only records it."""
        self.runner = runner


@unittest.skipUnless(Path(MERCURY_NEXT_SRC).is_dir(), f"mercury-next source missing: {MERCURY_NEXT_SRC}")
class NotificationIntegration(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        home = root / "home"
        home.mkdir()
        state_db = root / "state.db"
        saved = {key: os.environ.get(key) for key in
                 ("HOME", "MERCURY_STATE_DB", "MERCURY_CONFIG",
                  "CONTROL_ROOM_MERCURY_PROXY", "CONTROL_ROOM_MERCURY_NOTIFY_SECRET")}

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.addCleanup(restore)
        # The environment first: mercury resolves its control root from HOME and
        # the state DB at call time, so both sides must agree before anything runs.
        os.environ["HOME"] = str(home)
        os.environ["MERCURY_STATE_DB"] = str(state_db)
        os.environ["CONTROL_ROOM_MERCURY_NOTIFY_SECRET"] = SECRET
        if MERCURY_NEXT_SRC not in sys.path:
            sys.path.insert(0, MERCURY_NEXT_SRC)

        from mercury import proxy
        from mercury.bridges import Bridges, control_path
        from mercury.host import MercuryHost
        from mercury.notifications import TEMPLATES as MERCURY_TEMPLATES

        self.mercury_templates = MERCURY_TEMPLATES
        host = MercuryHost({"state_db": str(state_db),
                            "platforms": {"discord": {"home_channel": "42"}}})
        self.adapter = FakeAdapter()
        host.register_adapter(self.adapter)
        # The root defaults to location(config): the same path the proxy's own
        # ``request`` resolves, so one unix socket serves both sides.
        self.bridges = Bridges(host)

        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        self.loop = loop

        async def serve():
            with control_path(self.bridges.root) as path:
                return await asyncio.start_unix_server(self.bridges.handle, path=path)
        self.unix_server = asyncio.run_coroutine_threadsafe(serve(), loop).result(timeout=5)

        async def close_unix():
            self.unix_server.close()
            await self.unix_server.wait_closed()

        def shutdown_unix():
            asyncio.run_coroutine_threadsafe(close_unix(), loop).result(timeout=5)
        self.addCleanup(shutdown_unix)

        self.proxy_server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        threading.Thread(target=self.proxy_server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.proxy_server.shutdown(), self.proxy_server.server_close()))
        os.environ["CONTROL_ROOM_MERCURY_PROXY"] = f"http://127.0.0.1:{self.proxy_server.server_address[1]}"

        self.clock = Clock()
        router_root = root / "cr"
        router_root.mkdir()
        self.router_root = router_root
        self.notifier = FakeDesktopNotifier()
        self.router = NotificationRouter(router_root, now=self.clock,
                                          bridge=MercuryBridge(SECRET), notifier=self.notifier,
                                          backoff_base=10)

    def dead_url(self):
        """A loopback URL whose port is closed: connection refused, immediately."""
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{probe.getsockname()[1]}"
        probe.close()
        return url

    def test_a_health_event_delivers_through_the_whole_path(self):
        alert, duplicate = self.router.ingest("evt-int-1", "health-check", "yellow", "report-int", True)
        self.assertFalse(duplicate)
        self.assertEqual(alert["status"], "delivered")
        self.assertEqual(alert["via"], "mercury")
        self.assertEqual(len(self.adapter.sent), 1)
        chat_id, content, metadata = self.adapter.sent[0]
        self.assertEqual(chat_id, "42")                           # the configured home channel
        self.assertEqual(content, self.mercury_templates["yellow"])   # a fixed template only
        self.assertIsNone(metadata)
        self.assertEqual(self.notifier.calls, [])                 # success: no local alert

    def test_a_wrong_key_is_refused_and_falls_back_locally_once(self):
        router = NotificationRouter(self.router_root, now=self.clock,
                                    bridge=MercuryBridge("wrong-key"), notifier=self.notifier,
                                    backoff_base=10)
        alert, _ = router.ingest("evt-wrong", "health-check", "red", "r-w", True)
        self.assertEqual((alert["status"], alert["via"]), ("pending", "local"))
        self.assertIn("401", alert["lastError"])                  # the proxy's refusal surfaces
        self.assertIn("Not authorised", alert["lastError"])
        self.assertEqual(len(self.adapter.sent), 0)
        self.assertEqual(self.notifier.calls, [
            ("notification-routing:evt-wrong", TEMPLATES["red"], "Hygieia health check",
             URGENCY["red"])
        ])

    def test_an_outage_falls_back_locally_then_delivers_on_recovery(self):
        os.environ["CONTROL_ROOM_MERCURY_PROXY"] = self.dead_url()
        alert, _ = self.router.ingest("evt-out", "health-check", "yellow", "r-o", True)
        self.assertEqual((alert["status"], alert["via"]), ("pending", "local"))
        self.assertIn("Connection refused", alert["lastError"])   # connection failure surfaced
        self.assertEqual(len(self.notifier.calls), 1)
        self.assertEqual(len(self.adapter.sent), 0)
        # Mercury comes back; the bounded retry delivers through it.
        os.environ["CONTROL_ROOM_MERCURY_PROXY"] = f"http://127.0.0.1:{self.proxy_server.server_address[1]}"
        self.clock.value += 10
        self.router.pump()
        alert = self.router.get("evt-out")
        self.assertEqual(alert["status"], "delivered")
        self.assertEqual(alert["via"], "mercury")
        self.assertEqual(len(self.adapter.sent), 1)
        self.assertEqual(len(self.notifier.calls), 1)             # still exactly one local alert

    def test_a_restart_never_redelivers_and_local_alerts_stay_silent(self):
        os.environ["CONTROL_ROOM_MERCURY_PROXY"] = self.dead_url()
        self.router.ingest("evt-dup", "health-check", "yellow", "r-d", True)
        self.assertEqual(len(self.notifier.calls), 1)
        # A restart: a fresh router and notifier over the same durable store, Mercury back.
        os.environ["CONTROL_ROOM_MERCURY_PROXY"] = f"http://127.0.0.1:{self.proxy_server.server_address[1]}"
        restarted_notifier = FakeDesktopNotifier()
        restarted = NotificationRouter(self.router_root, now=self.clock,
                                       bridge=MercuryBridge(SECRET), notifier=restarted_notifier,
                                       backoff_base=10)
        alert, duplicate = restarted.ingest("evt-dup", "health-check", "red", "other", True)
        self.assertTrue(duplicate)
        self.assertEqual(alert["message"], TEMPLATES["yellow"])   # the record is unchanged
        self.clock.value += 10
        restarted.pump()
        alert = restarted.get("evt-dup")
        self.assertEqual((alert["status"], alert["via"]), ("delivered", "mercury"))
        self.assertEqual(len(self.adapter.sent), 1)               # delivered exactly once
        self.assertEqual(restarted_notifier.calls, [])            # the durable stamp keeps it silent

    def test_a_missing_destination_is_surfaced_and_falls_back_once(self):
        self.bridges.entries.pop("discord", None)                 # no home channel configured
        alert, _ = self.router.ingest("evt-nodest", "health-check", "yellow", "r-n", True)
        self.assertEqual(alert["status"], "pending")
        self.assertIn("503", alert["lastError"])
        self.assertIn("No notification destination", alert["lastError"])
        self.assertEqual(len(self.adapter.sent), 0)
        self.assertEqual(len(self.notifier.calls), 1)

    def test_a_failed_send_is_not_recorded_so_the_retry_delivers(self):
        self.adapter.success = False
        alert, _ = self.router.ingest("evt-retry", "health-check", "yellow", "r-r", True)
        self.assertEqual(alert["status"], "pending")
        self.assertIn("502", alert["lastError"])
        self.assertEqual(len(self.notifier.calls), 1)
        self.adapter.success = True
        self.clock.value += 10
        self.router.pump()
        alert = self.router.get("evt-retry")
        self.assertEqual(alert["status"], "delivered")
        self.assertEqual(len(self.adapter.sent), 2)               # one failed attempt, one delivered
        self.assertEqual(len(self.notifier.calls), 1)             # no second local alert


if __name__ == "__main__":
    unittest.main()
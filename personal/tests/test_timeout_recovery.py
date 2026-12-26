"""Timeout recovery warning and time_left tool tests (no runtime launch)."""
import json
import os
from itertools import chain, repeat
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch
from urllib.request import ProxyHandler, Request, build_opener

from native_runtime import (
    MAX_TIMEOUT_RECOVERIES,
    TIMEOUT_EXTENSION,
    TIMEOUT_WARNING,
    Runtime,
    _Session,
    time_warning,
    timeout_warning,
)
from recall_tools import TurnRecallServer


def rpc(url, name=None, arguments=None):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if name is not None:
        msg.update(method="tools/call", params={"name": name, "arguments": arguments or {}})
    request = Request(url, json.dumps(msg).encode(), {"Content-Type": "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
        return json.load(response)["result"]


class WarningTextTest(unittest.TestCase):
    def test_timeout_warning_tells_the_model_to_continue_and_warns_it_timed_out(self):
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c", thread_id="t")
        text = timeout_warning(session)
        self.assertIn("timed out", text)
        self.assertIn("do not restart", text)
        self.assertIn("existing work", text)

    def test_timeout_warning_adds_context_pressure_guidance(self):
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c", thread_id="t")
        session.context_sample = (125_000, 131_072, 0.0)
        text = timeout_warning(session)
        self.assertIn("125000/131072", text)
        self.assertIn("checkpoint", text)

    def test_proactive_time_warning_levels(self):
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c", thread_id="t")
        self.assertIn("about fifteen minutes", time_warning(session, 900, 1))
        self.assertIn("five minutes", time_warning(session, 300, 2))
        self.assertGreater(MAX_TIMEOUT_RECOVERIES, 0)
        self.assertGreater(TIMEOUT_EXTENSION, 0)
        self.assertIn("timed out", TIMEOUT_WARNING)


class TimeLeftSessionTest(unittest.TestCase):
    def test_reports_remaining_time_and_guidance(self):
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c", thread_id="t")
        now = time.monotonic()
        session.turn_started_at = now - 120
        session.turn_deadline = now + 1200
        state = session.time_left()
        self.assertEqual(state["status"], "active")
        self.assertTrue(1190 <= state["remaining_seconds"] <= 1205)
        self.assertTrue(115 <= state["elapsed_seconds"] <= 125)
        self.assertIn("Enough time", state["guidance"])

    def test_unknown_without_deadline(self):
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c", thread_id="t")
        self.assertEqual(session.time_left()["status"], "unknown")

    def test_final_warning_guidance(self):
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c", thread_id="t")
        now = time.monotonic()
        session.turn_started_at = now
        session.turn_deadline = now + 60
        self.assertIn("Five minutes", session.time_left()["guidance"])


class NativeTimeoutRecoveryTest(unittest.TestCase):
    def test_timeout_steers_warning_and_extends_instead_of_failing(self):
        import tempfile
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c",
                           thread_id="t", turn_id="u", status="running", started_turn=True)

        class Server:
            def __init__(self, session):
                self.session = session
                self.requests = []

            def request(self, method, params=None):
                self.requests.append((method, params))
                if method == "turn/steer" and "timed out" in params["input"][0]["text"]:
                    self.session.final_status = "completed"
                return len(self.requests)

            def send(self, message):
                pass

            def receive(self):
                return None

        server = Server(session)
        with tempfile.TemporaryDirectory() as tmp, \
                patch("native_runtime.TURN_TIMEOUT", 100), \
                patch("hooks.TIMEOUT_EXTENSION", 30), \
                patch("hooks.TIME_WARNING_SECONDS", 90), \
                patch("hooks.TIME_FINAL_WARNING_SECONDS", 30), \
                patch("native_runtime.time.monotonic", side_effect=chain([0, 0, 101], repeat(101))):
            Runtime(tmp)._follow(session, server, lambda message: None)
        self.assertEqual(session.timeout_recoveries, 1)
        steers = [params for method, params in server.requests if method == "turn/steer"]
        self.assertTrue(any("timed out" in params["input"][0]["text"] for params in steers))
        warnings = [e["message"] for e in session.events if e["type"] == "warning"]
        self.assertTrue(any("timed out" in message for message in warnings))
        self.assertEqual(session.turn_deadline, 131)

    def test_exhausted_budget_notices_without_ending_the_turn(self):
        import tempfile
        session = _Session(id="s", mycelium="m", workspace="w", path="/w", conversation="c",
                           thread_id="t", turn_id="u", status="running", started_turn=True)
        session.timeout_recoveries = MAX_TIMEOUT_RECOVERIES

        class Server:
            def __init__(self, session):
                self.session = session
                self.receives = 0

            def request(self, method, params=None):
                return 1

            def send(self, message):
                pass

            def receive(self):
                self.receives += 1
                if self.receives > 1:
                    self.session.final_status = "completed"
                return None

        server = Server(session)
        # A deadline already in the past with no recoveries left is advisory only.
        with tempfile.TemporaryDirectory() as tmp, patch("native_runtime.TURN_TIMEOUT", -1):
            Runtime(tmp)._follow(session, server, lambda message: None)
        self.assertEqual(session.timeout_recoveries, MAX_TIMEOUT_RECOVERIES)
        warnings = [event["message"] for event in session.events if event["type"] == "warning"]
        self.assertTrue(any("still running" in message for message in warnings))


class TimeLeftToolTest(unittest.TestCase):
    def setUp(self):
        self.time_left = Mock(return_value={"remaining_seconds": 42, "guidance": "keep moving"})
        server = TurnRecallServer(None, time_left=self.time_left)
        self.addCleanup(server.close)
        self.url = server.url

    def test_tools_list_exposes_time_left(self):
        self.assertEqual([tool["name"] for tool in rpc(self.url)["tools"]], ["time_left"])

    def test_time_left_call_and_cli(self):
        result = rpc(self.url, "time_left", {})
        self.assertEqual(json.loads(result["content"][0]["text"])["remaining_seconds"], 42)
        bad = rpc(self.url, "time_left", {"unexpected": True})
        self.assertTrue(bad["isError"])
        script = Path(__file__).resolve().parents[1] / "ripcord.py"
        env = {"CONTROL_ROOM_RECALL_URL": self.url}
        if sys.platform == "win32" and os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        cli = subprocess.run([sys.executable, "-I", str(script), "--time-left"],
                             env=env,
                             capture_output=True, text=True, timeout=5)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["remaining_seconds"], 42)


if __name__ == "__main__":
    unittest.main()

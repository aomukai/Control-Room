"""Run with PYTHONPATH=personal python -m unittest tests.test_ripcord.

Exercises the real ``TurnRecallServer``, ``RecallTools`` and
``Runtime._accept_ripcord``, and runs the real ``personal/ripcord.py`` as a
subprocess against the loopback turn server: loopback only, no external
network, no notifications, no restart.
"""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock

from native_runtime import Runtime, _Session
from recall_tools import RIPCORD_LIMIT, RecallTools, TurnRecallServer


RIPCORD = Path(__file__).resolve().parent.parent / "personal" / "ripcord.py"
BODY = "Objective: implement\nVerified: tests\nNext: inspect"


class LifecycleLog:
    """Stands in for the store: records the durable facts the runtime writes."""

    def __init__(self):
        self.events = []
        self.library = Mock()

    def record_lifecycle(self, scope, conversation, turn, kind, *, state=None, pred_turn=None,
                         succ_turn=None, detail=None, created=None):
        self.events.append({"kind": kind, "state": state, "detail": detail})
        return len(self.events)


class RipcordTurnTest(unittest.TestCase):
    def setUp(self):
        self.conversations = LifecycleLog()
        self.runtime = Runtime.__new__(Runtime)
        self.runtime._lock = threading.RLock()
        self.runtime._closing = False
        self.runtime._conversations = self.conversations
        self.runtime.continuation = Mock()
        self.runtime.notifier = Mock()
        self.session = _Session("turn1", "a" * 32, "workspace1", "/project", "chat1", None)
        self.session.rollover_enabled = True
        self.session.started_turn = True
        self.session.recall_enabled = True
        self.session.status = "running"
        self.server = TurnRecallServer(
            RecallTools(Mock(), "a" * 32, lambda *_args: None),
            ripcord=lambda data: self.runtime._accept_ripcord(self.session, data))
        self.addCleanup(self.server.close)
        self.port = int(self.server.url.split(":")[2].split("/")[0])
        self.path = "/" + self.server.url.rsplit("/", 1)[-1]

    def post(self, body, *, path=None, content_type="application/json", method="POST"):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            payload = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            connection.request(method, path or self.path, payload, {"Content-Type": content_type})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def ripcord(self, arguments, **kwargs):
        status, raw = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "ripcord", "arguments": arguments}}, **kwargs)
        return status, json.loads(raw)

    def cli(self, *args):
        env = {**os.environ, "CONTROL_ROOM_RECALL_URL": self.server.url}
        env.pop("CONTROL_ROOM_CODEX_API_KEY", None)
        return subprocess.run([sys.executable, str(RIPCORD), *args], env=env, timeout=60,
                              capture_output=True, text=True)

    def test_cli_handoff_is_accepted(self):
        result = self.cli("--objective", "implement", "--verified", "tests",
                          "--next-action", "inspect", "--continuation", "resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Handover accepted", result.stdout)
        self.assertEqual(self.session.ripcord_payload, BODY)
        self.assertFalse(self.session.ripcord_wait)
        self.assertEqual(self.conversations.events,
                         [{"kind": "checkpoint.accepted", "state": None,
                           "detail": {"waitingForUser": False}}])
        self.assertTrue(self.runtime._can_arm_continuation(self.session))

    def test_ineligible_rejection_names_the_reason(self):
        self.session.status = "approval"
        result = self.cli("--objective", "implement", "--verified", "tests",
                          "--next-action", "inspect")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Handoff rejected: The turn is approval, not running.", result.stderr)
        self.assertNotIn("Ripcord unavailable or handoff rejected.", result.stderr)
        self.assertIsNone(self.session.ripcord_payload)
        self.assertEqual(self.conversations.events,
                         [{"kind": "checkpoint.rejected", "state": None,
                           "detail": {"reason": "The turn is approval, not running."}}])

    def test_pending_work_is_named_not_a_malformed_handoff(self):
        handoff = {"objective": "o", "verified": "v", "next_action": "n"}
        self.session.approvals["request"] = 7
        status, body = self.ripcord(handoff)
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["content"][0]["text"],
                         "Handoff rejected: An approval is pending; answer it before pulling ripcord.")
        self.session.approvals.clear()
        _, body = self.ripcord(handoff)
        # Recall is informational, not a gate: once the approval is answered the
        # handover is accepted, and the only rejection on record is the named
        # approval reason — never a malformed-handoff placeholder.
        self.assertTrue(body["result"]["content"][0]["text"].startswith("Handover accepted"))
        self.assertEqual([event["detail"]["reason"] for event in self.conversations.events
                          if event["kind"] == "checkpoint.rejected"],
                         ["An approval is pending; answer it before pulling ripcord."])
        self.assertEqual([event["kind"] for event in self.conversations.events],
                         ["checkpoint.rejected", "checkpoint.accepted"])

    def test_outstanding_work_waits_below_the_safety_threshold(self):
        handoff = {"objective": "o", "verified": "v", "next_action": "n"}
        self.session.capture_tools["bash"] = ("commandExecution", "started")
        self.session.capture_tools["ripcord"] = ("mcpToolCall", "started")
        status, body = self.ripcord(handoff)
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["content"][0]["text"],
                         "Handoff rejected: Wait for outstanding tools before pulling ripcord.")
        self.assertIsNone(self.session.ripcord_payload)
        self.assertEqual([event["detail"]["reason"] for event in self.conversations.events],
                         ["Wait for outstanding tools before pulling ripcord."])

    def test_safety_threshold_aborts_outstanding_work_and_rolls_over(self):
        handoff = {"objective": "o", "verified": "v", "next_action": "n"}
        self.session.rollover_tier = 3
        self.session.capture_tools["bash"] = ("commandExecution", "started")
        self.session.capture_tools["ripcord"] = ("mcpToolCall", "started")
        status, body = self.ripcord(handoff)
        self.assertEqual(status, 200)
        self.assertFalse(body["result"].get("isError"))
        self.assertIn("Handover accepted", body["result"]["content"][0]["text"])
        self.assertEqual(self.session.ripcord_payload,
                         "Objective: o\nVerified: v\nNext: n\nAborted: command (started)")
        self.assertEqual(self.conversations.events,
                         [{"kind": "checkpoint.aborted", "state": None,
                           "detail": {"work": "command (started)"}},
                          {"kind": "checkpoint.accepted", "state": None,
                           "detail": {"waitingForUser": False}}])

    def test_safety_threshold_aborts_pending_steering(self):
        handoff = {"objective": "o", "verified": "v", "next_action": "n"}
        self.session.rollover_tier = 3
        self.session.steers.append("are you still there?")
        _, body = self.ripcord(handoff)
        self.assertFalse(body["result"].get("isError"))
        self.assertIn("Aborted: a steering message still being delivered", self.session.ripcord_payload)

    def test_malformed_and_oversized_handoffs_never_reach_the_turn(self):
        status, body = self.ripcord({"objective": "o", "verified": "v", "next_action": "n",
                                     "bogus": "x"})
        self.assertEqual(status, 200)
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["content"][0]["text"],
                         "Handoff rejected: Invalid handoff fields.")
        _, body = self.ripcord({"objective": "o" * (RIPCORD_LIMIT + 1), "verified": "v",
                                "next_action": "n"})
        self.assertTrue(body["result"]["isError"])
        self.assertEqual(body["result"]["content"][0]["text"],
                         "Handoff rejected: Invalid or oversized handoff.")
        self.assertEqual(self.conversations.events, [])

    def test_pause_is_accepted_but_never_armed(self):
        status, body = self.ripcord({"objective": "o", "verified": "v", "next_action": "n",
                                     "ask_user": "Which database?", "continuation": "wait"})
        self.assertEqual(status, 200)
        self.assertFalse(body["result"].get("isError"))
        self.assertIn("Handover accepted", body["result"]["content"][0]["text"])
        self.assertTrue(self.session.ripcord_wait)
        self.assertEqual(self.session.ripcord_question, "Which database?")
        self.assertFalse(self.runtime._can_arm_continuation(self.session))
        self.assertIn("waiting for the user's reply",
                      self.runtime._continuation_block(self.session))
        self.assertEqual(self.conversations.events,
                         [{"kind": "checkpoint.accepted", "state": None,
                           "detail": {"waitingForUser": True}}])

    def test_wrong_capability_is_forbidden(self):
        status, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "ripcord", "arguments": {"objective": "o",
                                                                              "verified": "v",
                                                                              "next_action": "n"}}},
                                 path="/" + "b" * 43)
        self.assertEqual(status, 403)
        self.assertEqual(body, b"")
        self.assertEqual(self.conversations.events, [])

    def test_malformed_rpc_is_rejected(self):
        for body, content_type in ((b"not json", "application/json"),
                                   ({"jsonrpc": "2.0", "id": 1}, "application/json"),
                                   ({"jsonrpc": "2.0", "id": 1, "method": "tools/call"}, "text/plain")):
            with self.subTest(content_type=content_type, body=body):
                status, _ = self.post(body, content_type=content_type)
                self.assertEqual(status, 400)
        status, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call"}, method="GET")
        self.assertEqual(status, 405)


if __name__ == "__main__":
    unittest.main()

"""Tests for mid-turn steering (ACP `_session/steering`).

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import unittest

from acp_runtime import SESSION_STEERING_METHOD, MAX_STEERS


class SteeringConstantsTest(unittest.TestCase):
    def test_method_name_matches_the_acp_extension(self):
        # claude-agent-acp / codex-acp use the underscore-prefixed extension method.
        self.assertEqual(SESSION_STEERING_METHOD, "_session/steering")

    def test_queue_is_bounded(self):
        self.assertIsInstance(MAX_STEERS, int)
        self.assertGreater(MAX_STEERS, 0)


class SteeringMethodTest(unittest.TestCase):
    """Exercise ACPRuntime.steer()'s validation without launching a process."""

    def _runtime(self):
        from acp_runtime import ACPRuntime
        from native_runtime import _Session
        runtime = ACPRuntime.__new__(ACPRuntime)   # skip __init__ (no data root/db)
        import threading
        runtime._lock = threading.RLock()
        session = _Session(
            id="s1", mycelium="m1", workspace="w", path="/w", conversation="c",
            thread_id="t1", status="running", started_turn=True,
        )
        runtime._sessions = {"s1": session}
        return runtime, session

    def test_steer_appends_when_running_and_supported(self):
        runtime, session = self._runtime()
        session.steering_supported = True
        result = runtime.steer("m1", "s1", "also add the risk section")
        self.assertEqual(result["pending"], 1)
        self.assertEqual(list(session.steers), ["also add the risk section"])

    def test_steer_rejected_when_runtime_has_no_support(self):
        runtime, session = self._runtime()
        session.steering_supported = False
        with self.assertRaises(Exception):
            runtime.steer("m1", "s1", "nudge")

    def test_steer_rejected_when_turn_finished(self):
        runtime, session = self._runtime()
        session.steering_supported = True
        session.status = "completed"
        with self.assertRaises(Exception):
            runtime.steer("m1", "s1", "too late")

    def test_steer_rejects_empty_message(self):
        runtime, session = self._runtime()
        session.steering_supported = True
        with self.assertRaises(Exception):
            runtime.steer("m1", "s1", "   ")


if __name__ == "__main__":
    unittest.main()

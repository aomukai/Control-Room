"""Lifecycle hook bus and time-budget policy tests."""
from types import SimpleNamespace
import unittest

from hooks import HookAction, HookBus, time_budget_hook


class HookBusTest(unittest.TestCase):
    def setUp(self):
        self.session = SimpleNamespace(timeout_warned=0, timeout_recoveries=0,
                                       turn_deadline=None, interrupt_deadline=None,
                                       context_sample=None)
        self.bus = HookBus()
        self.bus.on("turn.time", "time-budget", time_budget_hook)

    def context(self, now, deadline, **overrides):
        return {"session": self.session, "now": now, "deadline": deadline,
                "warning_active": True, "timed_out": now >= deadline, "recoverable": True, **overrides}

    def test_warning_recovery_and_expiry_are_audited(self):
        actions = self.bus.emit("turn.time", self.context(100, 1000, timed_out=False))
        self.assertEqual([action.kind for action in actions], ["warning"])
        self.assertEqual(self.session.timeout_warned, 1)
        self.assertIn("fifteen minutes", actions[0].detail["message"])

        actions = self.bus.emit("turn.time", self.context(2000, 1000))
        self.assertEqual([action.kind for action in actions], ["recover"])
        self.assertEqual(self.session.timeout_recoveries, 1)
        self.assertEqual(self.session.turn_deadline, 2000 + 1800)
        self.assertEqual(actions[0].detail["deadline"], self.session.turn_deadline)

        self.session.turn_deadline = 1000
        actions = self.bus.emit("turn.time", self.context(3000, 1000, recoverable=False))
        self.assertEqual([action.kind for action in actions], ["expired"])
        self.assertIn("still running", actions[0].detail["message"])
        # The advisory notice is emitted once; an exhausted budget never ends the turn.
        self.assertEqual(self.bus.emit("turn.time", self.context(3001, 1000, recoverable=False)), [])

        audit = self.bus.audit()
        self.assertEqual([entry["kind"] for entry in audit], ["warning", "recover", "expired"])
        self.assertTrue(all(entry["point"] == "turn.time" for entry in audit))
        self.assertTrue(all(entry["handler"] == "time-budget" for entry in audit))

    def test_an_unacknowledged_interrupt_still_ends_the_turn(self):
        self.session.interrupt_deadline = 500
        actions = self.bus.emit("turn.time", self.context(3000, 500, recoverable=False))
        self.assertEqual([action.kind for action in actions], ["timeout"])
        self.assertTrue(actions[0].detail["interrupted"])

    def test_hook_exception_is_audited_without_breaking_the_turn(self):
        def broken(_context):
            raise ValueError("bad hook")

        self.bus.on("turn.time", "broken", broken)
        actions = self.bus.emit("turn.time", self.context(100, 1000))
        self.assertEqual([action.kind for action in actions], ["warning"])
        self.assertEqual(self.bus.audit()[-1]["kind"], "error")
        self.assertIn("bad hook", self.bus.audit()[-1]["detail"]["error"])

    def test_audit_is_bounded(self):
        bus = HookBus(max_audit=2)
        bus.on("x", "h", lambda _context: HookAction("x", "h", "a", {}))
        for _ in range(4):
            bus.emit("x", {})
        self.assertEqual(len(bus.audit()), 2)


if __name__ == "__main__":
    unittest.main()

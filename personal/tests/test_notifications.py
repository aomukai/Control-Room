"""Desktop notifications for the host's own lifecycle facts.

Delivery is a seam: every test drives the real Runtime paths with a recording
backend, so no test starts ``notify-send`` or reaches the operator's desktop.
The process-wide notifier is inert until the host configures it, which is why a
harness that never configures one can never post a notification.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import subprocess
import threading
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from acp_runtime import ACPRuntime
import notifications
from conversations import Conversations
from memories import STATE_KINDS
from native_runtime import (
    CONVERSATION_PROFILE, NOTIFY_APPROVAL, NOTIFY_COMPLETE, NOTIFY_DECISION, NOTIFY_FAILED,
    NOTIFY_INTERRUPTED, Runtime, _Session,
)
from yolo import write_settings

PAYLOAD = ("Objective: notify the operator\n"
           "Verified: the host owns the fact\n"
           "Next: continue the task")
DESKTOP = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "DISPLAY": ":0"}


class Recorder:
    """A delivery backend that keeps what it was asked to show."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, title, body, urgency):
        self.calls.append((title, body, urgency))
        if self.error is not None:
            raise self.error


def recording(mode="on", *, env=None, error=None):
    """A notifier that records instead of talking to a desktop service."""
    recorder = Recorder(error)
    return notifications.Notifier(mode, backend=recorder, env={} if env is None else env), recorder


class Library:
    """The store's library surface, bound to one explicit scope."""

    def __init__(self, scope, root):
        self.scope = scope
        self.root = Path(root)

    def personal_ai(self):
        return {"id": self.scope, "name": "Mind"}

    def require_personal(self, scope):
        if scope != self.scope:
            raise KeyError(scope)

    def state_path(self, scope, kind):
        prefix, suffix = STATE_KINDS[kind]
        return self.root / f"{prefix}{scope}{suffix}"

    @contextmanager
    def identity_guard(self, scope):
        self.require_personal(scope)
        yield None


class Store(Conversations):
    """The real schema, store and read path on a temp file, without the host's
    single-instance lock file and background worker."""

    def __init__(self, root, scope):
        self.library = Library(scope, root)
        self.root = Path(root).resolve()  # the store only accepts canonical paths
        self.plan = None
        self.memory_processing = None
        self.presets = None
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.recovery_lock = threading.Lock()
        self.recovered_scope = None

    def seed(self, chat, turn, *, question="Q", owner=None, state="running"):
        """One turn of a native chat, as the start entry point would leave it."""
        with self.db(self.library.scope) as db:
            db.execute("INSERT OR IGNORE INTO chats VALUES (?,?,?)", (chat, "T", "now"))
            db.execute("INSERT OR IGNORE INTO chat_kinds VALUES (?,'native')", (chat,))
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture,continuation_owner) "
                       "VALUES(?,?,?,?,?,?,0,?)", (turn, chat, "now", question, "native", state, owner))
            db.execute("INSERT OR IGNORE INTO native_details VALUES (?,NULL)", (turn,))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ws = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.ws.cleanup)
        self.scope, self.chat = "a" * 32, "c" * 32
        self.workspace_path = str(Path(self.ws.name).resolve())
        self.store = Store(self.tmp.name, self.scope)
        self.started = []
        self.successors = []

    def settle(self, session, seconds=5):
        """Wait for the host's continuation to resolve."""
        from time import monotonic, sleep
        end = monotonic() + seconds
        while monotonic() < end:
            with self.runtime._lock:
                state = session.continuation
            if state not in ("waiting", "starting"):
                return state
            sleep(.02)
        return session.continuation

    def continue_turn(self, session, memory_grant=None):
        """Stand in for AgentRuntimes.continue_turn: a new live successor turn."""
        self.started.append((session.id, memory_grant))
        successor = _Session(uuid.uuid4().hex, self.scope, "ws", self.workspace_path, self.chat, None)
        successor.status, successor.predecessor = "running", session.id
        self.runtime._sessions[successor.id] = successor
        self.store.seed(self.chat, successor.id, question="Automatic continuation.")
        self.successors.append(successor.id)
        return {"sessionId": successor.id}


class NotifierTest(unittest.TestCase):
    """The module's own contract: what a mode means, and what never escapes."""

    def test_auto_needs_a_desktop_session_and_a_delivery_command(self):
        recorder = Recorder()
        # No session at all: not even an injected delivery command is used.
        self.assertFalse(notifications.Notifier("auto", backend=recorder, env={}).enabled)
        # A display without the session bus is not a desktop session.
        self.assertFalse(notifications.Notifier("auto", backend=recorder, env={"DISPLAY": ":0"}).enabled)
        self.assertFalse(notifications.Notifier(
            "auto", backend=recorder, env={"DBUS_SESSION_BUS_ADDRESS": "unix:path=b"}).enabled)
        # Wayland counts, and then the session makes delivery available.
        live = notifications.Notifier("auto", backend=recorder, env={
            "WAYLAND_DISPLAY": "wayland-0", "DBUS_SESSION_BUS_ADDRESS": "unix:path=b"})
        self.assertTrue(live.enabled)
        self.assertTrue(live.notify("id", "body"))
        self.assertEqual(len(recorder.calls), 1)

    def test_off_is_inert_whatever_else_is_available(self):
        recorder = Recorder()
        quiet = notifications.Notifier("off", backend=recorder, env=DESKTOP)
        self.assertFalse(quiet.enabled)
        self.assertFalse(quiet.notify("id", "body"))
        self.assertEqual(recorder.calls, [])
        # An unknown mode is not a way to enable delivery: it means "auto".
        self.assertFalse(notifications.Notifier("loud", backend=recorder, env={}).enabled)

    def test_a_delivery_carries_the_title_body_and_urgency(self):
        notifier, recorder = recording()
        self.assertTrue(notifier.notify("id", "first line\nsecond line", title="Title", urgency="critical"))
        self.assertEqual(recorder.calls, [("Title", "first line second line", "critical")])
        notifier.notify("id2", "x" * 5000, urgency="urgent")
        title, body, urgency = recorder.calls[1]
        self.assertEqual((title, urgency), (notifications.APP_NAME, "normal"))
        self.assertEqual(len(body), notifications.MAX_BODY)
        # An empty summary still names the app rather than showing a blank bubble.
        notifier.notify("id3", "   ")
        self.assertEqual(recorder.calls[2][1], notifications.APP_NAME)
        # A fact without a usable identity is not something to report.
        self.assertFalse(notifier.notify("", "body"))
        self.assertFalse(notifier.notify(None, "body"))
        self.assertEqual(len(recorder.calls), 3)

    def test_one_event_identity_is_delivered_once_per_process(self):
        notifier, recorder = recording()
        self.assertTrue(notifier.notify("turn:1:complete", "a"))
        self.assertFalse(notifier.notify("turn:1:complete", "a"))
        self.assertTrue(notifier.notify("turn:1:failed", "b"))
        self.assertEqual([call[1] for call in recorder.calls], ["a", "b"])
        # The memory of identities is bounded, and never survives the process:
        # a fresh notifier has seen nothing, so a restart cannot suppress a fact.
        for index in range(notifications.MAX_SEEN + 20):
            notifier.notify(f"event:{index}", "x")
        self.assertLessEqual(len(notifier._seen), notifications.MAX_SEEN)
        fresh, other = recording()
        self.assertTrue(fresh.notify("turn:1:complete", "a"))
        self.assertEqual([call[1] for call in other.calls], ["a"])

    def test_a_failing_delivery_never_escapes_and_is_not_retried(self):
        for error in (OSError("no bus"), ValueError("bad reply"), subprocess.SubprocessError("x")):
            notifier, recorder = recording(error=error)
            self.assertFalse(notifier.notify("id", "body"))
            # The identity was claimed before delivery: one bad service is not
            # asked again for a fact already reported.
            self.assertFalse(notifier.notify("id", "body"))
            self.assertEqual(len(recorder.calls), 1)

    def test_the_process_notifier_is_inert_until_the_host_configures_it(self):
        self.addCleanup(setattr, notifications, "_DEFAULT", notifications._DEFAULT)
        self.assertFalse(notifications.default().enabled)
        self.assertFalse(notifications.default().notify("id", "body"))
        configured = notifications.configure("off")
        self.assertIs(notifications.default(), configured)
        self.assertFalse(notifications.default().enabled)
        recorder = Recorder()
        notifications.configure("on", backend=recorder, env={})
        self.assertTrue(notifications.default().notify("id", "body"))
        self.assertEqual(len(recorder.calls), 1)


class RuntimeNotificationTest(Base):
    """The host's own facts, reported through the runtime's real paths."""

    def setUp(self):
        super().setUp()
        self.notifier, self.recorder = recording()
        self.runtime = Runtime(self.tmp.name, conversations=self.store, notifier=self.notifier)
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        self.runtime.continuation = self.continue_turn

    def session(self, turn_id, *, prose=True, **fields):
        turn = _Session(turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        turn.status, turn.rollover_enabled, turn.rollover_saved = "completed", True, True
        turn.resume = {"runtime_id": "codex", "provider": "configured", "memory_grant": None}
        if prose:
            turn.remember_message("answer", "the reply")  # the agent's captured answer
        for key, value in fields.items():
            setattr(turn, key, value)
        self.runtime._sessions[turn.id] = turn
        return turn

    def accept(self, turn, **fields):
        turn.started_turn, turn.recall_enabled = True, True
        turn.set_status("running")
        accepted = self.runtime._accept_ripcord(turn, {"objective": "notify the operator",
                                                       "verified": "the host owns the fact",
                                                       "next_action": "continue the task", **fields})
        self.assertTrue(accepted.startswith("Handover accepted"))
        return turn

    def finish(self, turn, status="completed", *, arm=True):
        self.runtime._finish_capture(turn, status)
        with self.runtime._lock:
            turn.set_status(status)
        if arm:
            self.runtime._schedule_continuation(turn)
        return turn

    def titles(self):
        return [call[0] for call in self.recorder.calls]

    def test_a_finished_turn_notifies_the_operator_once(self):
        turn = self.session("a" * 32)
        self.store.seed(self.chat, turn.id)
        self.finish(turn, "completed", arm=False)
        self.assertEqual(self.titles(), [NOTIFY_COMPLETE])
        title, body, urgency = self.recorder.calls[0]
        self.assertEqual(urgency, "normal")
        self.assertIn("the reply", body)
        # The same terminal capture reported again is the same fact.
        self.runtime._finish_capture(turn, "completed")
        self.assertEqual(len(self.recorder.calls), 1)

    def test_failure_and_interruption_are_critical_while_a_cancel_is_silent(self):
        failed = self.session("b" * 32, capture_error="The runtime crashed.")
        self.store.seed(self.chat, failed.id)
        self.finish(failed, "failed", arm=False)
        interrupted = self.session("d" * 32, closing=True)
        self.store.seed(self.chat, interrupted.id)
        self.finish(interrupted, "cancelled", arm=False)
        canceled = self.session("e" * 32)
        self.store.seed(self.chat, canceled.id)
        self.finish(canceled, "cancelled", arm=False)
        self.assertEqual(self.titles(), [NOTIFY_FAILED, NOTIFY_INTERRUPTED])
        self.assertEqual([call[2] for call in self.recorder.calls], ["critical", "critical"])
        self.assertIn("The runtime crashed.", self.recorder.calls[0][1])
        self.assertIn("The host stopped this core turn.", self.recorder.calls[1][1])

    def test_a_turn_that_continues_itself_is_not_an_event(self):
        turn = self.session("f" * 32, prose=False, ripcord_payload=None)
        self.store.seed(self.chat, turn.id)
        self.accept(turn)
        self.finish(turn)
        self.assertEqual(self.settle(turn), "started")
        self.assertEqual(self.recorder.calls, [])

    def test_a_held_checkpoint_notifies_the_decision_and_not_the_outcome(self):
        turn = self.session("1" * 32, prose=False, ripcord_payload=None)
        self.store.seed(self.chat, turn.id)
        self.accept(turn, ask_user="Which file should I change?")
        self.finish(turn)
        self.assertEqual(self.titles(), [NOTIFY_DECISION])
        self.assertIn("Which file should I change?", self.recorder.calls[0][1])
        # The decision is durable: recording it again is the same fact, not a
        # second notification.
        self.runtime._record_decision(turn)
        self.assertEqual(len(self.recorder.calls), 1)

    def test_a_checkpoint_the_host_could_not_continue_notifies(self):
        turn = self.session("2" * 32, ripcord_payload=PAYLOAD)
        self.store.seed(self.chat, turn.id)
        self.runtime._record_continuation(turn, state="failed", error="the runtime refused")
        self.assertEqual(self.titles(), [NOTIFY_INTERRUPTED])
        self.assertIn("the runtime refused", self.recorder.calls[0][1])
        self.runtime._record_continuation(turn, state="failed", error="the runtime refused")
        self.assertEqual(len(self.recorder.calls), 1)

    def test_a_mercury_origin_turn_stays_silent(self):
        # Mercury reports these turns over its own channel: a conversation turn
        # and a caller-owned continuation are the two trusted facts for that.
        for turn_id, fields in (("3" * 32, {"profile": CONVERSATION_PROFILE}),
                                ("4" * 32, {"continuation_owner": "caller"})):
            turn = self.session(turn_id, **fields)
            self.store.seed(self.chat, turn.id)
            self.finish(turn, "completed", arm=False)
        self.assertEqual(self.recorder.calls, [])
        held = self.session("5" * 32, prose=False, ripcord_payload=None, continuation_owner="caller")
        self.store.seed(self.chat, held.id)
        self.accept(held, ask_user="Which file?")
        self.finish(held)
        self.assertEqual(self.recorder.calls, [])

    def test_an_approval_request_notifies_once_and_yolo_never_does(self):
        turn = self.session("6" * 32)
        sent = []
        server = SimpleNamespace(send=sent.append)
        self.runtime._request_approval(turn, server, 7, "item/commandExecution/requestApproval",
                                       {"command": "ls -la", "cwd": "/workspace"})
        self.assertEqual(self.titles(), [NOTIFY_APPROVAL])
        self.assertIn("command needs your approval", self.recorder.calls[0][1])
        self.assertIn("ls -la", self.recorder.calls[0][1])
        self.assertEqual(sent, [])
        self.runtime._notify_approval(turn, next(iter(turn.approvals)), "command", "ls -la")
        self.assertEqual(len(self.recorder.calls), 1)
        # YOLO answers the request without a card, so there is nothing to report.
        write_settings(self.tmp.name, yolo=True)
        self.runtime._request_approval(turn, server, 8, "item/commandExecution/requestApproval",
                                       {"command": "ls -la", "cwd": "/workspace"})
        self.assertEqual(len(self.recorder.calls), 1)
        self.assertEqual(sent, [{"id": 8, "result": {"decision": "approve"}}])

    def test_the_acp_runtime_reports_through_the_same_notifier(self):
        acp = ACPRuntime(Path(self.tmp.name), self.store, {"id": "omp", "name": "Oh My Pi"},
                         notifier=self.notifier)
        turn = self.session("7" * 32)
        acp._notify_approval(turn, "req", "Agent tool", "Run a command")
        self.assertEqual(self.titles(), [NOTIFY_APPROVAL])
        self.assertIn("Agent tool needs your approval", self.recorder.calls[0][1])


if __name__ == "__main__":
    unittest.main()

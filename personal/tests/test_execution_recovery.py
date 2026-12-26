"""Recovery truth: a task survives a restart instead of being abandoned.

Stage 1 of the execution-persistence plan (docs/audits/EXECUTION-PERSISTENCE-AUDIT.md
§5). These tests pin the target behaviour red-first: today the host rewrites a
pending continuation to ``failed`` at startup, so a checkpoint that is still
durable and sealed is thrown away with no successor. After Stage 1 the pending
continuation stays re-adoptable and the startup path arms it through the registry.

Run with: PYTHONPATH=personal python3 -B -m unittest tests.test_execution_recovery
"""

import threading
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from conversations import Conversations
from memories import STATE_KINDS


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
    """The real schema and recovery path on a temp file, without the host's
    single-instance lock file and background worker."""

    def __init__(self, root, scope):
        self.library = Library(scope, root)
        self.root = Path(root).resolve()
        self.plan = None
        self.memory_processing = None
        self.presets = None
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.recovery_lock = threading.Lock()
        self.recovered_scope = None

    def seed(self, chat, turn, *, question="Q", owner="host", state="complete"):
        """One completed native turn, as the start entry point would leave it."""
        with self.db(self.library.scope) as db:
            db.execute("INSERT OR IGNORE INTO chats VALUES (?,?,?)", (chat, "T", "now"))
            db.execute("INSERT OR IGNORE INTO chat_kinds VALUES (?,'native')", (chat,))
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture,continuation_owner) "
                       "VALUES(?,?,?,?,?,?,0,?)", (turn, chat, "now", question, "native", state, owner))
            db.execute("INSERT OR IGNORE INTO native_details VALUES (?,NULL)", (turn,))

    def restart(self):
        """Forget that recovery ran, as a fresh host process would."""
        self.recovered_scope = None


class PendingContinuationSurvivesRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.scope = uuid.uuid4().hex
        self.chat = uuid.uuid4().hex
        self.turn = uuid.uuid4().hex
        self.store = Store(self.tmp.name, self.scope)

    def test_a_pending_continuation_is_not_failed_at_startup(self):
        """The checkpoint is still durable and sealed: a restart must leave the
        continuation pending for re-adoption, not resolve it to a failure."""
        self.store.seed(self.chat, self.turn)
        self.store.set_continuation(self.scope, self.chat, self.turn, "pending")
        self.store.restart()

        with self.store.db(self.scope) as db:
            row = db.execute("SELECT continuation, continuation_error FROM turns WHERE id=?",
                             (self.turn,)).fetchone()
        self.assertEqual(row["continuation"], "pending",
                         "a restart failed a continuation the host could still re-adopt")
        self.assertIsNone(row["continuation_error"])

    def test_startup_records_no_continuation_failure_event(self):
        """No lifecycle event may claim a continuation failed merely because the
        host restarted while it was pending."""
        self.store.seed(self.chat, self.turn)
        self.store.set_continuation(self.scope, self.chat, self.turn, "pending")
        self.store.restart()

        with self.store.db(self.scope):
            pass
        kinds = [event["kind"] for event in self.store.lifecycle(self.scope)["events"]]
        self.assertNotIn("continuation.failed", kinds)


if __name__ == "__main__":
    unittest.main()

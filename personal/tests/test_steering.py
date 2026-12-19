"""Tests for mid-turn steering (ACP `_session/steering`) and its persisted record.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from acp_runtime import SESSION_STEERING_METHOD, MAX_STEERS
from conversations import Conversations, SCHEMA, migrate_conversations


class SteeringConstantsTest(unittest.TestCase):
    def test_method_name_matches_the_acp_extension(self):
        # claude-agent-acp / codex-acp use the underscore-prefixed extension method.
        self.assertEqual(SESSION_STEERING_METHOD, "_session/steering")

    def test_queue_is_bounded(self):
        self.assertIsInstance(MAX_STEERS, int)
        self.assertGreater(MAX_STEERS, 0)


class SteeringMethodTest(unittest.TestCase):
    """Exercise ACPRuntime.steer()'s validation without launching a process."""

    def _runtime(self, conversations=None):
        from acp_runtime import ACPRuntime
        from native_runtime import _Session
        runtime = ACPRuntime.__new__(ACPRuntime)   # skip __init__ (no data root/db)
        import threading
        runtime._lock = threading.RLock()
        runtime._conversations = conversations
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

    def test_steer_is_recorded_on_the_running_turn(self):
        class Recorder:
            def __init__(self):
                self.calls = []
                self.events = []

            def record_steer(self, scope, conversation, turn, message, *, offset=0):
                self.calls.append((scope, conversation, turn, message, offset))
                return 1

            def record_lifecycle(self, scope, conversation, turn, kind, *,
                                 state=None, pred_turn=None, succ_turn=None, detail=None):
                self.events.append((scope, conversation, turn, kind, state, detail))

        recorder = Recorder()
        runtime, session = self._runtime(recorder)
        session.steering_supported = True
        runtime.steer("m1", "s1", "also add risk")
        self.assertEqual(recorder.calls, [("m1", "c", "s1", "also add risk", 0)])
        self.assertEqual(recorder.events,
                         [("m1", "c", "s1", "steer.accepted", "accepted", {"pending": 1})])


class SteerRecordTest(unittest.TestCase):
    """Exercise the real store methods against a temp SQLite file, without the
    host's lock file / library wiring."""

    class _Store(Conversations):
        def __init__(self, path):
            self.path = path

        @contextmanager
        def db(self, scope):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.row_factory = sqlite3.Row
                db.executescript(SCHEMA)
                migrate_conversations(db)
                yield db

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.store = self._Store(Path(self.tmp.name) / "turns.sqlite3")
        self.scope, self.chat, self.turn = "scope", "c" * 32, "t" * 32
        with self.store.db(self.scope) as db:
            db.execute("INSERT INTO chats VALUES (?,?,?)", (self.chat, "T", "now"))
            db.execute("INSERT INTO native_details VALUES (?,NULL)", (self.turn,))
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture) "
                       "VALUES(?,?,?,?,?,'running',1)", (self.turn, self.chat, "now", "Q", "codex-native"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_steer_appends_with_position_and_read_exposes_it(self):
        self.assertEqual(self.store.record_steer(self.scope, self.chat, self.turn, "also check LOS", offset=12), 1)
        self.assertEqual(self.store.record_steer(self.scope, self.chat, self.turn, "and the cast range", offset=40), 2)
        conversation = self.store.read(self.scope, self.chat)
        self.assertEqual(conversation["turns"][0]["steers"],
                         [{"text": "also check LOS", "offset": 12},
                          {"text": "and the cast range", "offset": 40}])

    def test_record_steer_ignores_a_finished_turn(self):
        with self.store.db(self.scope) as db:
            db.execute("UPDATE turns SET state='complete' WHERE id=?", (self.turn,))
        self.store.record_steer(self.scope, self.chat, self.turn, "too late")
        self.assertEqual(self.store.read(self.scope, self.chat)["turns"][0]["steers"], [])

    def test_migration_adds_the_column_to_an_old_table(self):
        path = Path(self.tmp.name) / "old.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE turns(id TEXT PRIMARY KEY, chat TEXT, created TEXT, question TEXT, "
                       "answer TEXT, error TEXT, core TEXT, state TEXT, capture INTEGER)")
            migrate_conversations(db)
            migrate_conversations(db)  # idempotent
            columns = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
        self.assertIn("steers", columns)


if __name__ == "__main__":
    unittest.main()

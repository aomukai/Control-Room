"""Host-side continuation lifecycle on the durable turn store.

A finished turn's continuation is host state, not an SSE announcement: the
successor session id is written in the same transaction that makes the turn
terminal (so no reader sees a terminal turn with a continuation still to run),
the store exposes the chain for a caller to follow, cancel reaches the live
successor, and a caller-owned continuation is never armed by the host. ACP
runtimes run the same lifecycle as native ones.

Readiness is supplied directly here; the seal and its gates are covered by
test_ide_continuation and test_native_continuation.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import sqlite3
import threading
import unittest
import uuid
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from acp_runtime import ACPRuntime
from conversations import Conversations
from memories import STATE_KINDS
from native_runtime import CONTINUATION_QUESTION, Runtime, _Session
from rollover import MARKER

PAYLOAD = ("Objective: ship the durable continuation link\n"
           "Verified: the turn store round-trips it\n"
           "Next: continue the task")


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


class Registry:
    """Stands in for AgentRuntimes: starts a continuation turn and resolves the
    runtime that owns a turn, which is how cancel reaches the successor."""

    def __init__(self, test, runtime):
        self.test, self.runtime = test, runtime

    def for_turn(self, scope, session_id):
        self.runtime._get(scope, session_id)  # ValueError for a turn it does not own
        return self.runtime

    def continue_turn(self, session):
        return self.test.continue_turn(session)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ws = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.ws.cleanup)
        self.scope, self.chat = "mind", "c" * 32
        self.workspace_path = str(Path(self.ws.name).resolve())
        self.store = Store(self.tmp.name, self.scope)
        self.started = []
        self.successors = []

    def turn(self, turn_id):
        return {t["id"]: t for t in self.store.read(self.scope, self.chat)["turns"]}[turn_id]

    def settle(self, session, seconds=5):
        """Wait for the host's continuation to resolve.

        Poll under the runtime lock: the writer holds it while it sets the
        in-memory state *and* writes the durable turn row, so observing the state
        here means the store already carries it — a lock-free read could return
        before the row a reader follows has been written."""
        end = monotonic() + seconds
        while monotonic() < end:
            with self.runtime._lock:
                state = session.continuation
            if state not in ("waiting", "starting"):
                return state
            sleep(.02)
        return session.continuation

    def continue_turn(self, session):
        """Stand in for AgentRuntimes.continue_turn: a new live successor turn."""
        self.started.append(session.id)
        successor = _Session(uuid.uuid4().hex, self.scope, "ws", self.workspace_path, self.chat, None)
        successor.status = "running"
        self.runtime._sessions[successor.id] = successor
        self.store.seed(self.chat, successor.id, question=CONTINUATION_QUESTION)
        self.successors.append(successor.id)
        return {"sessionId": successor.id}


class ContinuationChainTest(Base):
    """The ordering guarantee, the chain in the turn store, and single-flight."""

    first = "1" * 32

    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.tmp.name, conversations=self.store)
        # Readiness is the sealed checkpoint itself; the seal has its own tests.
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        self.runtime.continuation = Registry(self, self.runtime).continue_turn
        self.turn_session = self.session(self.first, ripcord_payload=PAYLOAD)

    def session(self, turn_id, *, prose=True, **fields):
        turn = _Session(turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        turn.status, turn.rollover_enabled, turn.rollover_saved = "completed", True, True
        turn.resume = {"runtime_id": "codex", "provider": "configured"}
        if prose:
            turn.remember_message("answer", "the reply")  # the agent's captured answer
        for key, value in fields.items():
            setattr(turn, key, value)
        if turn.ripcord_payload is not None:
            # A real acceptance records the handover's own digest. Without it the
            # turn has no bounded continuation snapshot and cannot be re-adopted.
            turn.ripcord_digest = sha256(turn.ripcord_payload.encode()).hexdigest()
        self.runtime._sessions[turn.id] = turn
        return turn

    def finish(self, turn, status="completed", *, arm=True):
        """The tail of Runtime._run: capture, publish the status, then arm."""
        self.runtime._finish_capture(turn, status)
        with self.runtime._lock:
            turn.set_status(status)
        if arm:
            self.runtime._schedule_continuation(turn)
        return turn

    def test_a_terminal_turn_never_hides_a_pending_continuation(self):
        self.store.seed(self.chat, self.turn_session.id)
        self.finish(self.turn_session, arm=False)
        # The turn row is final, and in the same read it says the continuation
        # is still to run: no reader can treat this as the end of the work.
        recorded = self.turn(self.turn_session.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertEqual(recorded["continuation"],
                         {"state": "pending", "owner": "host", "sessionId": None, "message": None})
        self.assertFalse(recorded["terminal"])
        self.assertEqual(self.started, [])

    def test_a_reader_follows_turn_to_successor_to_the_turn_after_it(self):
        self.store.seed(self.chat, self.turn_session.id)
        self.finish(self.turn_session)
        self.assertEqual(self.settle(self.turn_session), "started")
        successor = self.successors[0]
        self.assertEqual(self.started, [self.turn_session.id])
        self.assertEqual(self.turn_session.continuation_session, successor)
        recorded = self.turn(self.turn_session.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertEqual(recorded["continuation"],
                         {"state": "started", "owner": "host", "sessionId": successor, "message": None})
        self.assertFalse(recorded["terminal"])
        # The successor is the next link: its own turn carries the chain on.
        self.assertFalse(recorded["answer"] is None)
        self.assertIn(MARKER, recorded["answer"])
        self.assertIn("Objective: ship the durable continuation link", recorded["answer"])
        self.store.set_continuation(self.scope, self.chat, successor, "pending")
        self.assertEqual(self.turn(successor)["continuation"]["state"], "pending")
        self.assertFalse(self.turn(successor)["terminal"])
        self.assertFalse(self.turn(self.turn_session.id)["terminal"])
        # Only when the whole chain has resolved is the first turn finished.
        self.store.set_continuation(self.scope, self.chat, successor, None)
        self.store.finish_native(self.scope, self.chat, successor, "complete", "answer 2")
        self.assertTrue(self.turn(successor)["terminal"])
        self.assertTrue(self.turn(self.turn_session.id)["terminal"])

    def test_a_continuation_that_never_becomes_ready_resolves_to_failed(self):
        import native_runtime
        native_runtime.CONTINUATION_WAIT_SECONDS = 1
        self.addCleanup(setattr, native_runtime, "CONTINUATION_WAIT_SECONDS", 540)
        self.store.seed(self.chat, self.turn_session.id)
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: None
        self.finish(self.turn_session)
        self.assertEqual(self.settle(self.turn_session), "failed")
        recorded = self.turn(self.turn_session.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertEqual(recorded["continuation"]["state"], "failed")
        self.assertIn("not ready in time", recorded["continuation"]["message"])
        self.assertTrue(recorded["terminal"])
        self.assertEqual(self.started, [])

    def test_a_pending_continuation_left_by_a_restart_stays_pending_in_the_read_path(self):
        """The read path never resolves a pending continuation a restart left:
        the checkpoint is durable and re-adoptable, so a reader is never shown a
        failure the host did not observe and no successor is started by reading."""
        self.store.seed(self.chat, self.turn_session.id)
        self.finish(self.turn_session, arm=False)
        self.assertEqual(self.turn(self.turn_session.id)["continuation"]["state"], "pending")
        self.store.recovered_scope = None  # a restart: no waiter survived
        recovered = self.turn(self.turn_session.id)
        self.assertEqual(recovered["state"], "complete")
        self.assertEqual(recovered["continuation"],
                         {"state": "pending", "owner": "host", "sessionId": None, "message": None})
        kinds = [event["kind"] for event in self.store.lifecycle(self.scope)["events"]]
        self.assertNotIn("continuation.failed", kinds)
        self.assertEqual(self.started, [])
        self.assertEqual([entry["turnId"] for entry in self.store.pending_continuations(self.scope)],
                         [self.turn_session.id])

    def test_cancel_stops_the_live_successor(self):
        self.store.seed(self.chat, self.turn_session.id)
        self.finish(self.turn_session)
        self.assertEqual(self.settle(self.turn_session), "started")
        successor = self.successors[0]
        report = self.runtime.cancel(self.scope, self.turn_session.id)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["stopped"], [successor])
        self.assertEqual(report["continuation"], successor)
        self.assertEqual(self.runtime._sessions[successor].status, "cancelling")

    def test_a_pending_question_is_never_continued(self):
        paused = self.session("2" * 32, ripcord_payload=PAYLOAD, ripcord_wait=True)
        self.store.seed(self.chat, paused.id)
        self.finish(paused)
        recorded = self.turn(paused.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertIsNone(recorded["continuation"]["state"])
        self.assertTrue(recorded["terminal"])
        self.assertEqual(self.started, [])

    def test_a_checkpoint_turn_without_prose_still_arms_and_starts(self):
        """A genuine accepted handover that emitted no assistant text: the
        verified payload is the answer the host validated, so its absence must
        not settle the chain as terminal."""
        turn = self.session("5" * 32, prose=False, ripcord_payload=None)
        turn.started_turn, turn.recall_enabled = True, True
        turn.set_status("running")
        self.assertTrue(self.runtime._accept_ripcord(
            turn, {"objective": "ship the durable continuation link",
                   "verified": "the store round-trips it", "next_action": "continue the task"}
        ).startswith("Handover accepted"))
        self.assertIsNone(turn.capture_answer(partial=True))  # zero assistant chunks
        self.store.seed(self.chat, turn.id)
        self.finish(turn)
        self.assertEqual(self.settle(turn), "started")
        self.assertEqual(self.started, [turn.id])
        recorded = self.turn(turn.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertEqual(recorded["continuation"],
                         {"state": "started", "owner": "host", "sessionId": self.successors[0],
                          "message": None})
        self.assertFalse(recorded["terminal"])
        self.assertIn(MARKER, recorded["answer"])
        self.assertIn("Objective: ship the durable continuation link", recorded["answer"])

    def test_a_fabricated_checkpoint_payload_never_arms(self):
        """Loosening the prose term must not continue text the host never
        validated: a payload the checkpoint parse rejects is not a handoff."""
        turn = self.session("6" * 32, prose=False,
                            ripcord_payload="Objective: pretend this is a handover")
        self.store.seed(self.chat, turn.id)
        self.finish(turn)
        recorded = self.turn(turn.id)
        self.assertIsNone(recorded["continuation"]["state"])
        self.assertTrue(recorded["terminal"])
        self.assertEqual(self.started, [])
        # The acceptance gate refuses an incomplete handover outright.
        forged = self.session("7" * 32, prose=False, ripcord_payload=None)
        forged.started_turn, forged.recall_enabled, forged.status = True, True, "running"
        with self.assertRaisesRegex(ValueError, "Incomplete handover"):
            self.runtime._accept_ripcord(forged, {"objective": "", "verified": "checked",
                                                  "next_action": "go"})
        self.assertIsNone(forged.ripcord_payload)

    def test_the_host_arms_exactly_one_continuation_per_turn(self):
        self.store.seed(self.chat, self.turn_session.id)
        self.finish(self.turn_session, arm=False)
        # Two waiters may exist; only one continuation may start.
        self.runtime._schedule_continuation(self.turn_session)
        self.runtime._schedule_continuation(self.turn_session)
        self.assertEqual(self.settle(self.turn_session), "started")
        self.runtime.rollover_ready(self.scope, self.turn_session.id, "ws", resume=True)
        self.runtime._schedule_continuation(self.turn_session)
        sleep(.1)
        self.assertEqual(self.started, [self.turn_session.id])
        self.assertEqual(self.turn(self.turn_session.id)["continuation"]["state"], "started")

    def test_the_host_never_arms_a_caller_owned_turn(self):
        caller = self.session("3" * 32, ripcord_payload=PAYLOAD, continuation_owner="caller")
        self.store.seed(self.chat, caller.id, owner="caller")
        self.finish(caller)
        recorded = self.turn(caller.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertEqual(recorded["continuation"],
                         {"state": None, "owner": "caller", "sessionId": None, "message": None})
        self.assertTrue(recorded["terminal"])
        self.assertEqual(self.started, [])
        report = self.runtime.rollover_ready(self.scope, caller.id, "ws", resume=True)
        self.assertEqual((report["ready"], report["continuationOwner"], report["continuation"]),
                         (True, "caller", None))
        self.assertEqual(self.started, [])


class ContinuationOwnershipTest(Base):
    """Ownership is negotiated at the start entry point: one starter per checkpoint."""

    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.tmp.name, conversations=self.store)
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        self.runtime._run = lambda *args, **kwargs: None
        # The permission gate has its own tests; here it must simply allow the turn.
        self.runtime._recall_enabled = lambda *args: True
        with self.runtime._conversation_db() as db:
            self.runtime._initialize_db(db)
            db.execute("INSERT INTO conversations(id,mycelium,workspace,path,thread_id) VALUES (?,?,?,?,NULL)",
                       (self.chat, self.scope, "ws", self.workspace_path))

    def predecessor(self, turn_id, owner):
        with self.runtime._lock:
            previous = _Session(turn_id, self.scope, "ws", self.workspace_path, self.chat, None,
                                continuation_owner=owner)
            previous.status, previous.rollover_enabled, previous.rollover_saved = "completed", True, True
            self.runtime._sessions[previous.id] = previous
        return previous

    def test_a_second_starter_is_refused_while_the_host_owns_the_continuation(self):
        previous = self.predecessor("a" * 32, "host")
        previous.continuation, previous.continuation_session = "started", "b" * 32
        with self.assertRaisesRegex(ValueError, "Control Room owns continuation"):
            self.runtime.start(self.scope, "ws", self.workspace_path, self.chat, CONTINUATION_QUESTION,
                               [], resume_from=previous.id, rollover=True)

    def test_a_continuation_inherits_its_predecessors_owner(self):
        self.store.seed(self.chat, "a" * 32, state="complete")
        previous = self.predecessor("a" * 32, "caller")
        report = self.runtime.start(self.scope, "ws", self.workspace_path, self.chat, CONTINUATION_QUESTION,
                                    [], resume_from=previous.id, rollover=True)
        self.assertEqual(report["continuationOwner"], "caller")
        started = self.runtime._sessions[report["sessionId"]]
        self.assertEqual(started.continuation_owner, "caller")
        self.assertEqual(started.resume["continuation_owner"], "caller")
        recorded = self.turn(report["sessionId"])
        self.assertEqual(recorded["continuation"]["owner"], "caller")

    def test_an_explicit_host_owner_overrides_inheritance(self):
        self.store.seed(self.chat, "a" * 32, state="complete")
        previous = self.predecessor("a" * 32, "caller")
        report = self.runtime.start(self.scope, "ws", self.workspace_path, self.chat, CONTINUATION_QUESTION,
                                    [], resume_from=previous.id, rollover=True, continuation_owner="host")
        self.assertEqual(report["continuationOwner"], "host")
        self.assertEqual(self.turn(report["sessionId"])["continuation"]["owner"], "host")


class AcpContinuationTest(Base):
    """ACPRuntime._run arms the same continuation lifecycle as the native runtime."""

    turn_id = "4" * 32
    config = {"id": "test-acp", "name": "Test ACP", "command": "true"}

    class Server:
        """A one-turn ACP peer: the agent answers, then the turn ends."""

        def __init__(self):
            self.messages, self.sent, self.prompts, self.closed = [], [], 0, False

        def call(self, method, params, dispatch=None):
            if method == "initialize":
                return {"protocolVersion": 1, "agentCapabilities": {"loadSession": False}}
            if method == "session/new":
                self.messages.append({"method": "session/update", "params": {
                    "sessionId": "thread-1",
                    "update": {"sessionUpdate": "agent_message_chunk", "messageId": "answer",
                               "content": {"type": "text", "text": "the answer"}}}})
                return {"sessionId": "thread-1"}
            raise AssertionError(method)

        def request(self, method, params):
            self.sent.append((method, params))
            self.prompts += 1
            if method == "session/prompt":
                self.messages.append({"id": self.prompts, "result": {"stopReason": "end_turn"}})
            return self.prompts

        def send(self, message):
            self.sent.append(("send", message))

        def receive(self):
            if not self.messages:
                raise AssertionError("the fake ACP peer was asked for more messages than it had")
            return self.messages.pop(0)

        def close(self):
            self.closed = True

    def setUp(self):
        super().setUp()
        self.runtime = ACPRuntime(Path(self.tmp.name), self.store, dict(self.config))
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        self.runtime.continuation = Registry(self, self.runtime).continue_turn
        with self.runtime._conversation_db() as db:
            self.runtime._initialize_db(db)
        self.server_ = self.Server()
        self.runtime._launch = lambda session, command: self.server_

    def test_an_acp_turn_arms_and_records_the_same_continuation_chain(self):
        session = _Session(self.turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        session.rollover_enabled, session.ripcord_payload = True, PAYLOAD
        session.ripcord_digest = sha256(PAYLOAD.encode()).hexdigest()
        session.resume = {"runtime_id": self.runtime._runtime_id, "provider": "configured"}
        self.runtime._sessions[session.id] = session
        self.store.seed(self.chat, session.id)
        self.runtime._run(session, "true", "do the thing", [])
        self.assertEqual(self.settle(session), "started")
        self.assertEqual(self.started, [session.id])
        self.assertTrue(self.server_.closed)
        recorded = self.turn(session.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertIn("the answer", recorded["answer"])
        self.assertEqual(self.runtime._continuation_state(session)["sessionId"], self.successors[0])
        self.assertEqual(recorded["continuation"],
                         {"state": "started", "owner": "host", "sessionId": self.successors[0],
                          "message": None})
        self.assertFalse(recorded["terminal"])
        # Cancel reaches the successor the ACP turn started.
        report = self.runtime.cancel(self.scope, session.id)
        self.assertEqual(report["stopped"], [self.successors[0]])
        self.assertEqual(self.runtime._sessions[self.successors[0]].status, "cancelling")

    def test_an_acp_turn_with_a_pending_question_is_not_continued(self):
        session = _Session(self.turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        session.rollover_enabled, session.ripcord_payload = True, PAYLOAD
        session.ripcord_digest = sha256(PAYLOAD.encode()).hexdigest()
        session.resume = {"runtime_id": self.runtime._runtime_id, "provider": "configured"}
        session.ripcord_wait = True  # the handover stopped to ask a question
        self.runtime._sessions[session.id] = session
        self.store.seed(self.chat, session.id)
        self.runtime._run(session, "true", "do the thing", [])
        recorded = self.turn(session.id)
        self.assertEqual(recorded["state"], "complete")
        self.assertIsNone(recorded["continuation"]["state"])
        self.assertTrue(recorded["terminal"])
        self.assertEqual(self.started, [])


class MigrationTest(unittest.TestCase):
    """An old turn store gains the continuation columns in place."""

    def test_the_continuation_columns_are_added_to_an_old_turn_table(self):
        from conversations import migrate_conversations
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.row_factory = sqlite3.Row
                db.execute("CREATE TABLE turns(id TEXT PRIMARY KEY, chat TEXT, created TEXT, question TEXT, "
                           "answer TEXT, error TEXT, core TEXT, state TEXT, capture INTEGER)")
                migrate_conversations(db)
                migrate_conversations(db)  # idempotent
                columns = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
                db.execute("INSERT INTO turns(id,chat,state) VALUES('t','c','complete')")
                row = db.execute("SELECT continuation, continued_into, continuation_owner FROM turns").fetchone()
        self.assertLessEqual({"continuation", "continued_into", "continuation_owner", "continuation_error"},
                             columns)
        self.assertIsNone(row["continuation"])
        self.assertIsNone(row["continued_into"])
        self.assertIsNone(row["continuation_owner"])


if __name__ == "__main__":
    unittest.main()

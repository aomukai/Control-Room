"""Durable, ordered lifecycle events for host-owned continuation and steering.

A native turn's in-memory ``events`` deque is not durability: it is empty after
a restart. What a reader can follow is the store-backed log — the facts the
runtime actually observed, in the order it observed them, pageable by cursor,
readable from a second store instance on the same data directory, and never
claiming more than the runtime knew (so no steering event exists for a runtime
that cannot steer).

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import sqlite3
import threading
import unittest
import uuid
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

from acp_runtime import ACPRuntime
from conversations import Conversations, decision_id
from host import LIFECYCLE_ROUTE, Handler
from memories import InputError, STATE_KINDS
from native_runtime import CONTINUATION_QUESTION, Runtime, _Session

PAYLOAD = ("Objective: ship the durable lifecycle log\n"
           "Verified: the store round-trips it\n"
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

    def kinds(self):
        return [event["kind"] for event in self.store.lifecycle(self.scope)["events"]]

    def events(self, **options):
        return self.store.lifecycle(self.scope, **options)["events"]

    def continue_turn(self, session):
        """Stand in for AgentRuntimes.continue_turn: a new live successor turn."""
        self.started.append(session.id)
        successor = _Session(uuid.uuid4().hex, self.scope, "ws", self.workspace_path, self.chat, None)
        successor.status, successor.predecessor = "running", session.id
        self.runtime._sessions[successor.id] = successor
        self.store.seed(self.chat, successor.id, question=CONTINUATION_QUESTION)
        self.successors.append(successor.id)
        return {"sessionId": successor.id}


class LifecycleLogTest(Base):
    """The log the runtime writes: acceptance, successor start, a pause, a
    failure, and the restart that resolves what no waiter survived."""

    first = "1" * 32

    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.tmp.name, conversations=self.store)
        # Readiness is the sealed checkpoint itself; the seal has its own tests.
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        self.runtime.continuation = self.continue_turn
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

    def accept(self, turn, **fields):
        """Drive the real acceptance gate for a live turn already in the store."""
        turn.started_turn, turn.recall_enabled = True, True
        turn.set_status("running")
        accepted = self.runtime._accept_ripcord(turn, {"objective": "ship the durable lifecycle log",
                                                       "verified": "the store round-trips it",
                                                       "next_action": "continue the task", **fields})
        self.assertTrue(accepted.startswith("Handover accepted"))
        return turn

    def finish(self, turn, status="completed", *, arm=True):
        """The tail of Runtime._run: capture, publish the status, then arm."""
        self.runtime._finish_capture(turn, status)
        with self.runtime._lock:
            turn.set_status(status)
        if arm:
            self.runtime._schedule_continuation(turn)
        return turn

    def test_acceptance_and_successor_start_are_durable_and_ordered(self):
        turn = self.session("a" * 32, prose=False, ripcord_payload=None)
        self.store.seed(self.chat, turn.id)  # exists before the accept is recorded
        self.accept(turn)
        self.finish(turn)
        self.assertEqual(self.settle(turn), "started")
        successor = self.successors[0]
        log = self.store.lifecycle(self.scope)
        self.assertEqual([event["kind"] for event in log["events"]],
                         ["checkpoint.accepted", "continuation.started"])
        accepted, started = log["events"]
        self.assertEqual((accepted["turnId"], accepted["state"]), (turn.id, None))
        self.assertEqual(accepted["detail"], {"waitingForUser": False})
        self.assertEqual((started["turnId"], started["succTurnId"]), (turn.id, successor))
        self.assertEqual(started["detail"], {"owner": "host"})
        self.assertLess(accepted["id"], started["id"])
        # The same data directory, a fresh store instance: every fact survives.
        restarted = Store(self.tmp.name, self.scope)
        self.assertEqual(restarted.lifecycle(self.scope), log)
        self.assertEqual(restarted.lifecycle(self.scope)["count"], 2)

    def test_a_cursor_page_reproduces_the_log_without_gaps(self):
        self.store.seed(self.chat, self.turn_session.id)
        kinds = ("checkpoint.accepted", "checkpoint.decision_requested", "continuation.failed",
                 "steer.accepted")
        stamps = [f"2026-01-01T00:00:0{minute}+00:00" for minute in range(len(kinds))]
        for kind, at in zip(kinds, stamps):
            self.store.record_lifecycle(self.scope, self.chat, self.turn_session.id, kind, created=at)
        full = self.store.lifecycle(self.scope)
        self.assertEqual([event["kind"] for event in full["events"]], list(kinds))
        self.assertEqual([event["at"] for event in full["events"]], stamps)
        self.assertFalse(full["more"])
        # One event per page walks the whole log, in order, with no repeat.
        seen, cursor, more = [], None, True
        while more:
            page = self.store.lifecycle(self.scope, after=cursor, limit=1)
            self.assertEqual(page["count"], 1)
            seen.extend(event["id"] for event in page["events"])
            self.assertEqual(page["cursor"], seen[-1])
            cursor, more = page["cursor"], page["more"]
        self.assertEqual(seen, [event["id"] for event in full["events"]])
        # Newest first is the same log reversed, and its cursor walks back.
        backwards = list(reversed([event["id"] for event in full["events"]]))
        head = self.store.lifecycle(self.scope, order="desc", limit=2)
        self.assertEqual([event["id"] for event in head["events"]], backwards[:2])
        self.assertTrue(head["more"])
        tail = self.store.lifecycle(self.scope, order="desc", limit=2, after=head["cursor"])
        self.assertEqual([event["id"] for event in tail["events"]], backwards[2:])
        self.assertFalse(tail["more"])
        # An instant filter is inclusive and lexicographic on the stored stamp.
        self.assertEqual([event["kind"] for event in self.events(since=stamps[2])], list(kinds[2:]))
        self.assertEqual(self.events(since="2026-01-02T00:00:00+00:00"), [])
        self.assertEqual(len(self.events(limit=1000, order="asc")), len(kinds))

    def test_a_paused_checkpoint_asks_for_a_decision_and_starts_nothing(self):
        turn = self.session("b" * 32, prose=False, ripcord_payload=None)
        self.store.seed(self.chat, turn.id)
        self.accept(turn, ask_user="Which file should I change?")
        self.finish(turn)
        events = self.events()
        self.assertEqual(events[0]["kind"], "checkpoint.accepted")
        self.assertEqual(events[0]["detail"], {"waitingForUser": True})
        self.assertNotIn("continuation.started", self.kinds())
        self.assertNotIn("continuation.failed", self.kinds())
        asked = [event for event in events if event["kind"] == "checkpoint.decision_requested"]
        # The decision is announced exactly once, in the same transaction that
        # makes the pause durable, carrying the id and the question answered.
        question = "Which file should I change?"
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]["detail"],
                         {"decisionId": decision_id(self.chat, turn.id), "question": question})
        self.assertEqual(asked[0]["state"], "awaiting_decision")
        self.assertEqual(asked[0]["turnId"], turn.id)
        recorded = self.turn(turn.id)
        self.assertEqual(recorded["continuation"],
                         {"state": "awaiting_decision", "owner": "host", "sessionId": None,
                          "message": None})
        self.assertEqual(recorded["pendingDecision"],
                         {"id": decision_id(self.chat, turn.id), "turnId": turn.id,
                          "conversationId": self.chat, "question": question, "state": "pending",
                          "successorId": None, "message": None,
                          "createdAt": recorded["pendingDecision"]["createdAt"]})
        self.assertIsInstance(recorded["pendingDecision"]["createdAt"], str)
        self.assertFalse(recorded["terminal"])
        self.assertEqual(self.started, [])

    def test_a_continuation_that_never_becomes_ready_records_why(self):
        import native_runtime
        native_runtime.CONTINUATION_WAIT_SECONDS = 1
        self.addCleanup(setattr, native_runtime, "CONTINUATION_WAIT_SECONDS", 540)
        self.store.seed(self.chat, self.turn_session.id)
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: None
        self.finish(self.turn_session)
        self.assertEqual(self.settle(self.turn_session), "failed")
        failed = [event for event in self.events() if event["kind"] == "continuation.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["state"], "failed")
        self.assertEqual(failed[0]["turnId"], self.turn_session.id)
        self.assertIn("not ready in time", failed[0]["detail"]["reason"])
        self.assertNotIn("continuation.started", self.kinds())
        self.assertEqual(self.started, [])

    def test_a_pending_continuation_left_by_a_restart_stays_re_adoptable(self):
        """A restart is not a failure. The sealed checkpoint is still durable and
        the snapshot written with the row is enough to continue it, so the read
        path leaves it pending for a fresh host to re-adopt."""
        self.store.seed(self.chat, self.turn_session.id)
        self.finish(self.turn_session, arm=False)
        self.assertEqual(self.turn(self.turn_session.id)["continuation"]["state"], "pending")
        self.store.recovered_scope = None  # a restart: no waiter survived
        recovered = self.turn(self.turn_session.id)
        self.assertEqual(recovered["continuation"]["state"], "pending")
        self.assertNotIn("continuation.failed", self.kinds())
        self.assertEqual(self.started, [])
        # The row still carries the bounded snapshot a fresh host rebuilds from.
        pending = self.store.pending_continuations(self.scope)
        self.assertEqual([entry["turnId"] for entry in pending], [self.turn_session.id])
        self.assertEqual(pending[0]["snapshot"]["digest"], self.turn_session.ripcord_digest)


class SteerLifecycleTest(Base):
    """A live ACP turn records acceptance separately from the agent's own
    confirmation that it injected the message."""

    turn_id = "4" * 32
    config = {"id": "test-acp", "name": "Test ACP", "command": "true"}

    class Peer:
        """A one-turn ACP peer that advertises steering and answers the steering
        request before the prompt, so the delivery is observed mid-turn."""

        def __init__(self, outcome="injected"):
            self.outcome = outcome
            self.messages, self.deferred, self.sent, self.closed = [], [], [], False

        def call(self, method, params, dispatch=None):
            if method == "initialize":
                return {"protocolVersion": 1, "_meta": {"steering": {"supported": True}}}
            if method == "session/new":
                self.messages.append({"method": "session/update", "params": {
                    "sessionId": "thread-1",
                    "update": {"sessionUpdate": "agent_message_chunk", "messageId": "answer",
                               "content": {"type": "text", "text": "the answer"}}}})
                return {"sessionId": "thread-1"}
            raise AssertionError(method)

        def request(self, method, params):
            self.sent.append(method)
            if method == "_session/steering":
                self.messages.append({"id": len(self.sent), "result": {"outcome": self.outcome}})
            elif method == "session/prompt":
                # Served last: the steering reply must be consumed first.
                self.deferred.append({"id": len(self.sent), "result": {"stopReason": "end_turn"}})
            else:
                raise AssertionError(method)
            return len(self.sent)

        def send(self, message):
            self.sent.append(message)

        def receive(self):
            if self.messages:
                return self.messages.pop(0)
            if self.deferred:
                return self.deferred.pop(0)
            raise AssertionError("the fake ACP peer ran out of messages")

        def close(self):
            self.closed = True

    def setUp(self):
        super().setUp()
        self.runtime = ACPRuntime(Path(self.tmp.name), self.store, dict(self.config))
        with self.runtime._conversation_db() as db:
            self.runtime._initialize_db(db)
        self.session_ = _Session(self.turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        self.runtime._sessions[self.session_.id] = self.session_
        self.store.seed(self.chat, self.session_.id)

    def run_turn(self, outcome="injected", text="also add the risk section"):
        peer = self.Peer(outcome)
        self.runtime._launch = lambda session, command: peer
        session = self.session_
        session.steering_supported, session.started_turn, session.status = True, True, "running"
        accepted = self.runtime.steer(self.scope, session.id, text)
        self.runtime._run(session, "true", "do the thing", [])
        self.assertTrue(peer.closed)
        return accepted

    def test_acceptance_and_the_agents_delivery_are_separate_ordered_facts(self):
        accepted = self.run_turn()
        self.assertEqual(accepted, {"status": "running", "pending": 1})
        events = self.events()
        self.assertEqual([event["kind"] for event in events if event["kind"].startswith("steer.")],
                         ["steer.accepted", "steer.delivered"])
        self.assertEqual(events[0]["detail"], {"pending": 1})
        self.assertEqual(events[0]["state"], "accepted")
        self.assertEqual((events[1]["state"], events[1]["detail"]), ("injected", None))
        self.assertTrue(all(event["turnId"] == self.session_.id for event in events))
        self.assertEqual(self.turn(self.session_.id)["state"], "complete")

    def test_an_agent_that_reports_anything_else_is_not_a_delivery(self):
        self.run_turn(outcome="rejected")
        kinds = self.kinds()
        self.assertEqual(kinds.count("steer.accepted"), 1)
        self.assertEqual(kinds.count("steer.failed"), 1)
        self.assertNotIn("steer.delivered", kinds)
        failed = [event for event in self.events() if event["kind"] == "steer.failed"][0]
        self.assertEqual(failed["state"], "rejected")  # the agent's word, verbatim

    def test_a_native_turn_that_is_not_live_refuses_a_steer_without_logging_one(self):
        native = Runtime(self.tmp.name, conversations=self.store)
        session = _Session(self.turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        session.started_turn, session.status = True, "completed"
        native._sessions[session.id] = session
        with self.assertRaises(InputError):
            native.steer(self.scope, session.id, "nudge")
        self.assertEqual(self.kinds(), [])


class NativeSteerTest(Base):
    """A native (Codex) turn accepts an operator steer, sends it as its own
    ``turn/steer``, and records only the delivery the runtime confirmed.

    The queue is drained by the real ``Runtime._follow``; the app-server is the
    fake underneath it, so the reply branch that turns a confirmation into a
    delivered fact is exercised, not mocked."""

    turn_id = "5" * 32

    class Server:
        """One steer request, and the reply the runtime reads back for it."""

        def __init__(self, session, reply):
            self.session = session
            self.reply = reply
            self.sent, self.pending, self.next_id = [], [], 0

        def request(self, method, params):
            assert method == "turn/steer", method
            self.next_id += 1
            self.pending.append(self.reply(self.next_id, self.session))
            return self.next_id

        def receive(self):
            if self.pending:
                return self.pending.pop(0)
            self.session.final_status = "completed"  # end the follow loop after delivery
            return None

        def send(self, message):
            self.sent.append(message)

    def steer(self, reply):
        runtime = Runtime(self.tmp.name, conversations=self.store)
        session = _Session(self.turn_id, self.scope, "ws", self.workspace_path, self.chat, None)
        session.started_turn, session.status = True, "running"
        session.thread_id, session.turn_id = "thread-1", self.turn_id
        runtime._sessions[session.id] = session
        self.store.seed(self.chat, session.id)
        accepted = runtime.steer(self.scope, session.id, "also check the risk section")
        server = self.Server(session, reply)
        runtime._follow(session, server, lambda message: runtime._dispatch(session, server, message))
        return accepted, session

    def test_the_confirmed_steer_is_recorded_as_delivered(self):
        accepted, session = self.steer(lambda rpc, s: {"id": rpc, "result": {"turnId": s.turn_id}})
        self.assertEqual(accepted, {"status": "running", "pending": 1})
        self.assertEqual([event["status"] for event in session.events if event["type"] == "steer"],
                         ["sent", "injected"])
        self.assertEqual(self.kinds(), ["steer.accepted", "steer.delivered"])

    def test_a_reply_naming_another_turn_is_not_a_delivery(self):
        _, session = self.steer(lambda rpc, s: {"id": rpc, "result": {"turnId": "some-other-turn"}})
        self.assertEqual([event["status"] for event in session.events if event["type"] == "steer"],
                         ["sent", "failed"])
        self.assertEqual(self.kinds(), ["steer.accepted", "steer.failed"])


class LifecycleRouteTest(unittest.TestCase):
    """The headless read API: path, parameters, defaults and refusals."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.scope, self.chat, self.turn = "a" * 32, "c" * 32, "b" * 32
        self.store = Store(self.tmp.name, self.scope)
        self.store.seed(self.chat, self.turn)
        self.handler = Handler.__new__(Handler)
        self.handler.server = SimpleNamespace(library=self.store.library, conversations=self.store)
        self.handler.json = Mock()
        self.handler.command = "GET"

    def read(self, query=""):
        target = SimpleNamespace(path=f"/api/mycelia/{self.scope}/lifecycle-events", query=query)
        match = LIFECYCLE_ROUTE.fullmatch(target.path)
        self.assertIsNotNone(match)
        self.handler.lifecycle(match, target)
        return self.handler.json.call_args.args

    def test_a_page_carries_the_cursor_and_the_facts(self):
        self.store.record_lifecycle(self.scope, self.chat, self.turn, "checkpoint.accepted",
                                    detail={"waitingForUser": False})
        self.store.record_lifecycle(self.scope, self.chat, self.turn, "continuation.started",
                                    succ_turn="d" * 32)
        status, payload = self.read("limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(payload["scope"], self.scope)
        self.assertEqual((payload["order"], payload["count"], payload["more"]), ("asc", 1, True))
        self.assertEqual([event["kind"] for event in payload["events"]], ["checkpoint.accepted"])
        self.assertEqual(payload["cursor"], payload["events"][0]["id"])
        status, payload = self.read(f"after={payload['cursor']}&limit=1")
        self.assertEqual([event["kind"] for event in payload["events"]], ["continuation.started"])
        self.assertFalse(payload["more"])
        self.assertEqual(payload["events"][0]["succTurnId"], "d" * 32)

    def test_filters_and_order_are_applied(self):
        self.store.record_lifecycle(self.scope, self.chat, self.turn, "steer.accepted")
        status, payload = self.read(f"conversation={self.chat}&turn={self.turn}&order=desc")
        self.assertEqual((payload["order"], payload["count"]), ("desc", 1))
        self.assertEqual(self.read("conversation=" + "e" * 32)[1]["count"], 0)
        self.assertEqual(self.read("turn=" + "e" * 32)[1]["count"], 0)

    def test_unknown_or_malformed_parameters_are_refused(self):
        for query in ("bogus=1", "limit=1&limit=2", "limit=abc", "limit=12345", "limit=0",
                      "after=xyz", "order=sideways", "turn=nope", "conversation=nope"):
            with self.subTest(query=query):
                with self.assertRaises(InputError):
                    self.read(query)
        target = SimpleNamespace(path=f"/api/mycelia/{self.scope}/lifecycle-events", query="")
        self.handler.command = "POST"
        with self.assertRaises(KeyError):
            self.handler.lifecycle(LIFECYCLE_ROUTE.fullmatch(target.path), target)
        outside = SimpleNamespace(path=f"/api/mycelia/{'f' * 32}/lifecycle-events", query="")
        with self.assertRaises(KeyError):
            self.handler.lifecycle(LIFECYCLE_ROUTE.fullmatch(outside.path), outside)


if __name__ == "__main__":
    unittest.main()

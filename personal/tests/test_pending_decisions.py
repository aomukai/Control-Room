"""Durable host-owned decision pauses for Ripcord checkpoints.

A checkpoint that stops for the user is not an in-memory pause: the host records
one durable decision for the turn, the turn's continuation reads
``awaiting_decision``, and a reader follows the pending question through the
turn store. Answering the decision starts its single successor turn (the answer
is that turn's own question), cancelling it resolves the pause with no successor,
and after a restart the decision is rebuilt from its continuation snapshot so it
stays answerable as long as the sealed checkpoint still verifies.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import threading
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from conversations import Conversations, decision_id
from host import NATIVE_ROUTE, Handler
from memories import InputError
from native_runtime import CONTINUATION_QUESTION, Runtime, _Session

PAYLOAD = ("Objective: ship the durable decision pause\n"
           "Verified: the store round-trips it\n"
           "Next: continue the task")


class Library:
    """The store's library surface, bound to one explicit scope."""

    def __init__(self, scope):
        self.scope = scope

    def personal_ai(self):
        return {"id": self.scope, "name": "Mind"}

    def require_personal(self, scope):
        if scope != self.scope:
            raise KeyError(scope)

    @contextmanager
    def identity_guard(self, scope):
        self.require_personal(scope)
        yield None


class Store(Conversations):
    """The real schema, store and read path on a temp file, without the host's
    single-instance lock file and background worker."""

    def __init__(self, root, scope):
        self.library = Library(scope)
        self.root = Path(root).resolve()  # the store only accepts canonical paths
        self.plan = None
        self.memory_processing = None
        self.presets = None
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.recovery_lock = threading.Lock()
        self.recovered_scope = None

    def seed(self, chat, turn, *, question="Q", owner=None, state="complete"):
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

    def kinds(self):
        return [event["kind"] for event in self.store.lifecycle(self.scope)["events"]]

    def events(self, **options):
        return self.store.lifecycle(self.scope, **options)["events"]


class DecisionStoreTest(Base):
    """The durable decision row on its own: one per turn, resolved once."""

    turn_id = "1" * 32

    def setUp(self):
        super().setUp()
        self.store.seed(self.chat, self.turn_id)
        self.decision = self.store.record_decision(self.scope, self.chat, self.turn_id, "Which file?")

    def other_id(self):
        return self.decision[:-1] + ("0" if self.decision[-1] != "0" else "1")

    def test_a_decision_is_durable_visible_and_unresolved(self):
        self.assertEqual(self.decision, decision_id(self.chat, self.turn_id))
        recorded = self.turn(self.turn_id)
        self.assertEqual(recorded["continuation"],
                         {"state": "awaiting_decision", "owner": "host", "sessionId": None,
                          "message": None})
        self.assertEqual(recorded["pendingDecision"],
                         {"id": self.decision, "turnId": self.turn_id, "conversationId": self.chat,
                          "question": "Which file?", "state": "pending", "successorId": None,
                          "message": None, "createdAt": recorded["pendingDecision"]["createdAt"]})
        self.assertIsInstance(recorded["pendingDecision"]["createdAt"], str)
        self.assertFalse(recorded["terminal"])
        # A second store instance on the same directory sees the same decision.
        other = Store(self.tmp.name, self.scope)
        self.assertEqual(other.decision(self.scope, self.turn_id), self.store.decision(self.scope, self.turn_id))

    def test_record_decision_is_idempotent(self):
        again = self.store.record_decision(self.scope, self.chat, self.turn_id, "A different question?")
        self.assertEqual(again, self.decision)
        self.assertEqual(self.store.decision(self.scope, self.turn_id)["question"], "Which file?")
        self.assertEqual(self.kinds().count("checkpoint.decision_requested"), 1)
        self.assertEqual(self.turn(self.turn_id)["continuation"]["state"], "awaiting_decision")

    def test_a_wrong_or_unknown_decision_id_is_refused(self):
        for wrong in ("f" * 32, self.other_id()):
            with self.subTest(wrong=wrong):
                with self.assertRaises(InputError):
                    self.store.claim_decision(self.scope, self.turn_id, wrong)
        with self.assertRaises(InputError):
            self.store.mark_decision_answered(self.scope, self.turn_id, "f" * 32, "d" * 32)
        with self.assertRaises(InputError):
            self.store.mark_decision_cancelled(self.scope, self.turn_id, "f" * 32, "reason")
        self.assertEqual(self.store.decision(self.scope, self.turn_id)["state"], "pending")

    def test_claim_answer_and_cancel_resolve_one_decision_once(self):
        claimed = self.store.claim_decision(self.scope, self.turn_id, self.decision)
        self.assertEqual(claimed["state"], "starting")
        # A second claim does not steal an in-flight decision, and the claim
        # alone is not a resolution.
        self.assertEqual(self.store.claim_decision(self.scope, self.turn_id, self.decision)["state"],
                         "starting")
        self.assertEqual(self.turn(self.turn_id)["continuation"]["state"], "awaiting_decision")
        successor = "d" * 32
        answered = self.store.mark_decision_answered(self.scope, self.turn_id, self.decision, successor)
        self.assertEqual((answered["state"], answered["successorId"]), ("answered", successor))
        recorded = self.turn(self.turn_id)
        self.assertEqual(recorded["continuation"],
                         {"state": "started", "owner": "host", "sessionId": successor,
                          "message": None})
        self.assertIsNone(recorded["pendingDecision"])
        # Idempotent: the same answer reports its successor and starts nothing.
        again = self.store.mark_decision_answered(self.scope, self.turn_id, self.decision, "e" * 32)
        self.assertEqual(again["successorId"], successor)
        self.assertEqual(self.kinds().count("decision.answered"), 1)
        self.assertEqual(self.kinds().count("continuation.started"), 1)
        # An answered decision is history, not cancellable.
        with self.assertRaises(InputError):
            self.store.mark_decision_cancelled(self.scope, self.turn_id, self.decision, "too late")
        self.assertEqual(self.store.decision(self.scope, self.turn_id)["state"], "answered")

    def test_release_returns_a_claimed_decision_to_pending(self):
        self.store.claim_decision(self.scope, self.turn_id, self.decision)
        self.store.release_decision(self.scope, self.turn_id, self.decision)
        self.assertEqual(self.store.decision(self.scope, self.turn_id)["state"], "pending")
        self.assertEqual(self.turn(self.turn_id)["continuation"]["state"], "awaiting_decision")

    def test_cancelling_resolves_with_no_successor(self):
        self.store.claim_decision(self.scope, self.turn_id, self.decision)
        cancelled = self.store.mark_decision_cancelled(self.scope, self.turn_id, self.decision, "Not now.")
        self.assertEqual((cancelled["state"], cancelled["message"]), ("cancelled", "Not now."))
        recorded = self.turn(self.turn_id)
        self.assertEqual(recorded["continuation"],
                         {"state": "failed", "owner": "host", "sessionId": None, "message": "Not now."})
        self.assertIsNone(recorded["pendingDecision"])
        self.assertTrue(recorded["terminal"])
        # Idempotent for an already cancelled decision; never answerable again.
        self.assertEqual(
            self.store.mark_decision_cancelled(self.scope, self.turn_id, self.decision, "x")["state"],
            "cancelled")
        self.assertEqual(self.kinds().count("decision.cancelled"), 1)
        self.assertEqual(self.kinds().count("continuation.failed"), 1)
        with self.assertRaises(InputError):
            self.store.mark_decision_answered(self.scope, self.turn_id, self.decision, "d" * 32)

    def test_recover_keeps_a_pending_decision_and_fails_a_claimed_one(self):
        claimed_turn = "2" * 32
        self.store.seed(self.chat, claimed_turn)
        claimed = self.store.record_decision(self.scope, self.chat, claimed_turn, "Which branch?")
        self.store.claim_decision(self.scope, claimed_turn, claimed)
        self.store.recovered_scope = None  # a restart: nothing survived in memory
        pending = self.turn(self.turn_id)
        self.assertEqual(self.store.decision(self.scope, self.turn_id)["state"], "pending")
        self.assertEqual(pending["continuation"]["state"], "awaiting_decision")
        self.assertEqual(pending["pendingDecision"]["id"], self.decision)
        self.assertFalse(pending["terminal"])
        # A decision claimed for answering had no answer after the restart, so
        # it resolves like any other continuation with no successor.
        failed = self.turn(claimed_turn)
        self.assertEqual(self.store.decision(self.scope, claimed_turn)["state"], "failed")
        self.assertEqual(failed["continuation"]["state"], "failed")
        self.assertIn("restart", failed["continuation"]["message"])
        self.assertIsNone(failed["pendingDecision"])
        self.assertTrue(failed["terminal"])
        restarted = [e for e in self.events() if e["kind"] == "continuation.failed"]
        self.assertEqual(len(restarted), 1)
        self.assertEqual(restarted[0]["detail"],
                         {"reason": "The host restarted while the decision was being answered.",
                          "restart": True})


class RuntimeBase(Base):
    """A live native runtime whose start entry point spawns no process and whose
    readiness is a sealed checkpoint supplied directly."""

    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.tmp.name, conversations=self.store)
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        self.runtime._run = lambda *args, **kwargs: None  # start() must not spawn a process
        self.runtime._recall_access = lambda *args: (True, None, None)
        self.runtime.continuation = self.continue_turn
        with self.runtime._conversation_db() as db:
            self.runtime._initialize_db(db)
            db.execute("INSERT INTO conversations VALUES (?,?,?,?,NULL)",
                       (self.chat, self.scope, "ws", self.workspace_path))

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
        """Drive the real acceptance gate for a live turn already in the store."""
        turn.started_turn, turn.recall_enabled = True, True
        turn.set_status("running")
        accepted = self.runtime._accept_ripcord(turn, {"objective": "ship the durable decision pause",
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

    def pause(self, turn_id, question="Which file should I change?"):
        """A live checkpoint that stopped for the user: accepted, then finished."""
        turn = self.session(turn_id, prose=False, ripcord_payload=None)
        self.store.seed(self.chat, turn.id, state="running")
        self.accept(turn, ask_user=question)
        self.finish(turn)
        return turn

    def continue_turn(self, session, memory_grant=None):
        """Stand in for AgentRuntimes.continue_turn: a new live successor turn."""
        self.started.append((session.id, memory_grant))
        successor = _Session(uuid.uuid4().hex, self.scope, "ws", self.workspace_path, self.chat, None)
        successor.status, successor.predecessor = "running", session.id
        self.runtime._sessions[successor.id] = successor
        self.store.seed(self.chat, successor.id, question=CONTINUATION_QUESTION, state="running")
        self.successors.append(successor.id)
        return {"sessionId": successor.id}


class DecisionPauseTest(RuntimeBase):
    """A checkpoint that paused for the user: recorded once, answered once."""

    def test_a_paused_checkpoint_records_one_decision_with_its_question(self):
        turn = self.pause("b" * 32)
        asked = [event for event in self.events() if event["kind"] == "checkpoint.decision_requested"]
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]["detail"],
                         {"decisionId": decision_id(self.chat, turn.id),
                          "question": "Which file should I change?"})
        self.assertEqual(asked[0]["state"], "awaiting_decision")
        self.assertNotIn("continuation.started", self.kinds())
        self.assertNotIn("continuation.failed", self.kinds())
        recorded = self.turn(turn.id)
        self.assertEqual(recorded["continuation"]["state"], "awaiting_decision")
        self.assertEqual(recorded["pendingDecision"]["state"], "pending")
        self.assertFalse(recorded["terminal"])
        self.assertEqual(self.started, [])

    def test_answering_starts_exactly_one_successor_whose_question_is_the_answer(self):
        turn = self.pause("b" * 32)
        answer = "Change personal/host.py."
        report = self.runtime.answer_decision(self.scope, turn.id,
                                              decision_id(self.chat, turn.id), answer)
        successor = report["sessionId"]
        self.assertEqual(report, {"status": "started", "sessionId": successor, "turnId": successor,
                                  "conversationId": self.chat, "decisionId": decision_id(self.chat, turn.id),
                                  "duplicate": False})
        self.assertIn(successor, self.runtime._sessions)
        self.assertEqual(self.turn(successor)["question"], answer)
        recorded = self.turn(turn.id)
        self.assertEqual(recorded["continuation"],
                         {"state": "started", "owner": "host", "sessionId": successor, "message": None})
        self.assertIsNone(recorded["pendingDecision"])
        decision = self.store.decision(self.scope, turn.id)
        self.assertEqual((decision["state"], decision["successorId"]), ("answered", successor))
        self.assertEqual(self.kinds().count("decision.answered"), 1)
        self.assertEqual(self.kinds().count("continuation.started"), 1)
        self.assertNotIn("continuation.failed", self.kinds())

    def test_a_duplicate_answer_reports_the_same_successor_and_starts_nothing(self):
        turn = self.pause("b" * 32)
        reference = decision_id(self.chat, turn.id)
        first = self.runtime.answer_decision(self.scope, turn.id, reference, "answer one")
        sessions = dict(self.runtime._sessions)
        turns = len(self.store.read(self.scope, self.chat)["turns"])
        second = self.runtime.answer_decision(self.scope, turn.id, reference, "answer two")
        self.assertEqual(second["duplicate"], True)
        self.assertEqual(second["sessionId"], first["sessionId"])
        self.assertEqual(dict(self.runtime._sessions), sessions)
        self.assertEqual(len(self.store.read(self.scope, self.chat)["turns"]), turns)
        self.assertEqual(self.kinds().count("decision.answered"), 1)

    def test_a_browser_reply_to_the_pause_resolves_the_decision(self):
        turn = self.pause("b" * 32)
        report = self.runtime.start(self.scope, "ws", self.workspace_path, self.chat,
                                    "Continue with the migration.", [], rollover=True)
        successor = report["sessionId"]
        self.assertEqual(self.turn(successor)["question"], "Continue with the migration.")
        decision = self.store.decision(self.scope, turn.id)
        self.assertEqual((decision["state"], decision["successorId"]), ("answered", successor))
        self.assertEqual(self.turn(turn.id)["continuation"],
                         {"state": "started", "owner": "host", "sessionId": successor, "message": None})
        self.assertEqual(self.kinds().count("decision.answered"), 1)
        self.assertEqual(self.kinds().count("continuation.started"), 1)

    def test_the_automatic_continuation_still_arms_and_starts(self):
        turn = self.session("d" * 32, ripcord_payload=PAYLOAD)
        self.store.seed(self.chat, turn.id, state="running")
        self.finish(turn)
        self.assertEqual(self.settle_continuation(turn), "started")
        self.assertEqual(self.started, [(turn.id, None)])
        self.assertEqual(self.turn(turn.id)["continuation"]["state"], "started")
        self.assertIsNone(self.turn(turn.id)["pendingDecision"])
        self.assertIsNone(self.store.decision(self.scope, turn.id))
        self.assertNotIn("checkpoint.decision_requested", self.kinds())

    def settle_continuation(self, session, seconds=5):
        from time import monotonic, sleep
        end = monotonic() + seconds
        while session.continuation in ("waiting", "starting") and monotonic() < end:
            sleep(.02)
        return session.continuation


class AnswerRouteTest(RuntimeBase):
    """The live POST answer route: decision id and answer straight to the runtime."""

    def handler(self, owns):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            library=self.store.library, conversations=self.store,
            agents=SimpleNamespace(owns=lambda scope, session_id: owns))
        handler.json = Mock()
        handler.command = "POST"
        handler.body = lambda *args, **kwargs: {}
        return handler

    def route(self, handler, session_id, operation):
        path = f"/api/mycelia/{self.scope}/native/{session_id}/{operation}"
        handler.native(NATIVE_ROUTE.fullmatch(path), SimpleNamespace(path=path, query=""))

    def test_the_answer_route_reports_the_started_successor(self):
        turn = self.pause("b" * 32)
        handler = self.handler(self.runtime)
        handler.body = lambda required, optional=(): {"decisionId": decision_id(self.chat, turn.id),
                                                      "answer": "Change personal/host.py."}
        self.route(handler, turn.id, "answer")
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "started")
        self.assertEqual(payload["decisionId"], decision_id(self.chat, turn.id))
        self.assertEqual(self.store.decision(self.scope, turn.id)["state"], "answered")

    def test_a_turn_with_no_durable_decision_is_still_unknown(self):
        self.store.seed(self.chat, "9" * 32)
        with self.assertRaisesRegex(ValueError, "Unknown turn"):
            self.route(self.handler(None), "9" * 32, "cancel")


class RestartResolutionTest(RuntimeBase):
    """A decision that outlived its runtime session: the durable decision and
    its continuation snapshot rebuild the pause in a fresh runtime."""

    def setUp(self):
        super().setUp()
        self.paused = self.pause("b" * 32)
        self.answer = "Change personal/host.py."

    def restarted(self):
        """A fresh runtime on the same store and conversation database: no live
        session for the paused turn, exactly what a host restart leaves."""
        runtime = Runtime(self.tmp.name, conversations=self.store)
        runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        runtime._run = lambda *args, **kwargs: None
        runtime._recall_access = lambda *args: (True, None, None)
        return runtime

    def handler(self, runtime):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            library=self.store.library, conversations=self.store,
            agents=SimpleNamespace(
                owns=lambda scope, session_id: None,  # no live session survives
                answer_decision=lambda scope, session_id, decision_id, answer, memory_grant=None:
                    runtime.answer_decision(scope, session_id, decision_id, answer,
                                            memory_grant=memory_grant)))
        handler.json = Mock()
        handler.command = "POST"
        handler.body = lambda *args, **kwargs: {"decisionId": decision_id(self.chat, self.paused.id),
                                                "answer": self.answer}
        return handler

    def route(self, handler, session_id, operation):
        path = f"/api/mycelia/{self.scope}/native/{session_id}/{operation}"
        handler.native(NATIVE_ROUTE.fullmatch(path), SimpleNamespace(path=path, query=""))

    def test_answering_after_a_restart_starts_the_successor_from_the_snapshot(self):
        runtime = self.restarted()
        seen = []
        runtime._sealed_checkpoint = (lambda session, workspace, read=False:
                                      seen.append(session.ripcord_digest) or "body")
        handler = self.handler(runtime)
        self.route(handler, self.paused.id, "answer")
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "started")
        successor = payload["sessionId"]
        self.assertFalse(payload["duplicate"])
        self.assertIn(successor, runtime._sessions)
        self.assertEqual(self.turn(successor)["question"], self.answer)
        decision = self.store.decision(self.scope, self.paused.id)
        self.assertEqual((decision["state"], decision["successorId"]), ("answered", successor))
        self.assertEqual(self.turn(self.paused.id)["continuation"],
                         {"state": "started", "owner": "host", "sessionId": successor, "message": None})
        self.assertEqual(self.kinds().count("decision.answered"), 1)
        self.assertEqual(self.kinds().count("continuation.started"), 1)
        self.assertEqual(seen, [self.paused.ripcord_digest])
        # The same answer again reports the successor already started.
        turns = len(self.store.read(self.scope, self.chat)["turns"])
        self.route(handler, self.paused.id, "answer")
        status, duplicate = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual((duplicate["duplicate"], duplicate["sessionId"]), (True, successor))
        self.assertEqual(len(self.store.read(self.scope, self.chat)["turns"]), turns)

    def test_a_browser_reply_after_a_restart_resolves_the_decision(self):
        runtime = self.restarted()
        seen = []
        runtime._sealed_checkpoint = (lambda session, workspace, read=False:
                                      seen.append(session.ripcord_digest) or "body")
        report = runtime.start(self.scope, "ws", self.workspace_path, self.chat,
                               self.answer, [], rollover=True)
        successor = report["sessionId"]
        self.assertEqual(self.turn(successor)["question"], self.answer)
        decision = self.store.decision(self.scope, self.paused.id)
        self.assertEqual((decision["state"], decision["successorId"]), ("answered", successor))
        self.assertEqual(self.turn(self.paused.id)["continuation"],
                         {"state": "started", "owner": "host", "sessionId": successor, "message": None})
        self.assertEqual(self.kinds().count("decision.answered"), 1)
        self.assertEqual(self.kinds().count("continuation.started"), 1)
        self.assertEqual(seen, [self.paused.ripcord_digest])

    def test_two_fresh_runtimes_rebuild_the_same_persisted_digest(self):
        reference = decision_id(self.chat, self.paused.id)
        for _ in range(2):
            predecessor = self.restarted()._recovered_predecessor(self.scope, self.chat, reference)
            self.assertIsNotNone(predecessor)
            self.assertEqual(predecessor.id, self.paused.id)
            self.assertEqual(predecessor.ripcord_digest, self.paused.ripcord_digest)
            self.assertTrue(predecessor.ripcord_wait)
            self.assertEqual(predecessor.continuation_owner, "host")
        snapshot = self.store.decision_snapshot(self.scope, self.paused.id)
        self.assertEqual(snapshot["digest"], self.paused.ripcord_digest)
        self.assertEqual(snapshot["resume"]["runtime_id"], "codex")

    def test_a_decision_without_a_continuation_snapshot_stays_unanswerable(self):
        with self.store.db(self.scope) as db:
            db.execute("UPDATE pending_decisions SET continuation=NULL WHERE scope=? AND turn=?",
                       (self.scope, self.paused.id))
        handler = self.handler(self.restarted())
        with self.assertRaisesRegex(ValueError, "did not survive the restart"):
            self.route(handler, self.paused.id, "answer")
        self.assertEqual(self.store.decision(self.scope, self.paused.id)["state"], "pending")
        self.assertEqual(self.turn(self.paused.id)["continuation"]["state"], "awaiting_decision")

    def test_cancelling_after_a_restart_resolves_the_durable_decision(self):
        handler = self.handler(self.restarted())
        self.route(handler, self.paused.id, "cancel")
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["decision"], decision_id(self.chat, self.paused.id))
        self.assertEqual(self.store.decision(self.scope, self.paused.id)["state"], "cancelled")
        recorded = self.turn(self.paused.id)
        self.assertEqual(recorded["continuation"]["state"], "failed")
        self.assertTrue(recorded["terminal"])
        self.assertEqual(self.kinds().count("decision.cancelled"), 1)
        self.assertEqual(self.kinds().count("continuation.failed"), 1)


if __name__ == "__main__":
    unittest.main()

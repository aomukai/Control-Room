"""Tests for OMP delegation provenance and subagent-experience capture.

A delegated subagent execution lands in its own Mycelium experience with its
own provenance (execution id, parent execution/turn, role, core, configured and
observed model, objective, status, receipt), is queued through the normal
outbox/processing pipeline, and is idempotent per execution id.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from conversations import Conversations, delegation_ids

SCOPE = "a" * 32


class FakeLibrary:
    def __init__(self, root):
        self.root = root

    def require_personal(self, scope):
        if scope != SCOPE:
            raise KeyError(scope)

    def personal_ai(self):
        return None

    def identity(self, scope):
        return None

    def capture(self, scope, value, *, operation_id=None, source="control-room", provenance=None):
        return {"id": str(operation_id)}


class FakeProcessing:
    def __init__(self):
        self.enqueued = []

    def enqueue(self, db, turn):
        self.enqueued.append(turn)

    def close(self):
        pass


def _record(execution):
    return {
        "executionId": execution,
        "parentExecutionId": "11111111-2222-3333-4444-555555555555",
        "parentTurnId": "b" * 32,
        "parentConversationId": "c" * 32,
        "toolCallId": "call_abc",
        "role": "scout",
        "modelRole": "@smol",
        "coreId": "d" * 32,
        "coreName": "LFM3 1.7B・Local",
        "configuredModel": "lfm3-1.7b",
        "observedModel": "3d7788c8/lfm3-1.7b",
        "objective": "find every hostile humanoid encounter",
        "status": "completed",
        "exitCode": 0,
        "transcript": "captured",
        "receipt": {"conversationId": "e" * 32, "turnId": "f" * 32},
        "origin": "delegation",
    }


class DelegationCaptureTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.library = FakeLibrary(self.root)
        self.conversations = Conversations(self.library, self.root)
        self.addCleanup(self.conversations.close)
        self.processing = FakeProcessing()
        self.conversations.memory_processing = self.processing

    def test_record_delegation_creates_its_own_provenanced_experience(self):
        record = _record("ExecAlpha")
        turn = self.conversations.record_delegation(
            SCOPE, "c" * 32, "b" * 32, record, question="find things", answer="Assistant: I found them.")
        chat, expected_turn = delegation_ids("ExecAlpha")
        self.assertEqual(turn, expected_turn)
        with sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3") as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM turns WHERE id=?", (expected_turn,)).fetchone()
            prov = db.execute("SELECT snapshot FROM turn_provenance WHERE turn=?", (expected_turn,)).fetchone()
            outbox = db.execute("SELECT role, body, state FROM outbox WHERE turn=?", (expected_turn,)).fetchall()
        self.assertEqual(row["chat"], chat)
        self.assertEqual(row["core"], "delegation")
        self.assertEqual(row["state"], "complete")
        self.assertEqual(row["question"], "find things")
        snapshot = json.loads(prov["snapshot"])
        self.assertEqual(snapshot["origin"], "delegation")
        self.assertEqual(snapshot["executionId"], "ExecAlpha")
        self.assertEqual(snapshot["parentExecutionId"], record["parentExecutionId"])
        self.assertEqual(snapshot["parentTurnId"], "b" * 32)
        self.assertEqual(snapshot["parentConversationId"], "c" * 32)
        self.assertEqual(snapshot["toolCallId"], "call_abc")
        self.assertEqual(snapshot["role"], "scout")
        self.assertEqual(snapshot["coreId"], "d" * 32)
        self.assertEqual(snapshot["configuredModel"], "lfm3-1.7b")
        self.assertEqual(snapshot["observedModel"], "3d7788c8/lfm3-1.7b")
        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual(snapshot["transcript"], "captured")
        self.assertEqual(snapshot["receipt"], record["receipt"])
        self.assertIn("completedAt", snapshot)
        self.assertEqual({item["role"] for item in outbox}, {"user", "assistant"})
        self.assertTrue(all(item["state"] == "queued" for item in outbox))
        self.assertEqual(self.processing.enqueued, [expected_turn])

    def test_repeated_execution_id_never_duplicates(self):
        record = _record("ExecBeta")
        first = self.conversations.record_delegation(
            SCOPE, "c" * 32, "b" * 32, record, question="q", answer="a")
        second = self.conversations.record_delegation(
            SCOPE, "c" * 32, "b" * 32, record, question="q", answer="a")
        self.assertEqual(first, second)
        with sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3") as db:
            turns = db.execute("SELECT COUNT(*) FROM turns WHERE core='delegation'").fetchone()[0]
            outbox = db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        self.assertEqual(turns, 1)
        self.assertEqual(outbox, 2)
        self.assertEqual(len(self.processing.enqueued), 1)

    def test_distinct_executions_get_distinct_experiences(self):
        self.conversations.record_delegation(SCOPE, "c" * 32, "b" * 32, _record("ExecOne"),
                                             question="q1", answer="a1")
        self.conversations.record_delegation(SCOPE, "c" * 32, "b" * 32, _record("ExecTwo"),
                                             question="q2", answer="a2")
        with sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3") as db:
            turns = db.execute("SELECT COUNT(*) FROM turns WHERE core='delegation'").fetchone()[0]
            chats = db.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        self.assertEqual(turns, 2)
        self.assertEqual(chats, 2)

    def test_missing_execution_id_is_rejected(self):
        from memories import InputError
        with self.assertRaises(InputError):
            self.conversations.record_delegation(SCOPE, "c" * 32, "b" * 32, {"role": "scout"},
                                                 question="q", answer="a")

    def test_parent_turn_provenance_records_delegations(self):
        chat, turn = "b" * 32, "9" * 32
        with self.conversations.db(SCOPE) as db:
            db.execute("INSERT INTO chats VALUES (?,?,?)", (chat, "Parent", "2026-12-15T00:00:00+00:00"))
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture) "
                       "VALUES(?,?,?,?,?,?,1)",
                       (turn, chat, "2026-12-15T00:00:00+00:00", "q", "oh-my-pi", "running"))
            db.execute("INSERT INTO native_details VALUES (?,NULL)", (turn,))
            db.execute("INSERT INTO turn_provenance VALUES (?,?)",
                       (turn, json.dumps({"scopeId": SCOPE, "conversationId": chat, "turnId": turn,
                                          "origin": "native"})))
        record = _record("ExecGamma")
        self.conversations.finish_native(SCOPE, chat, turn, "complete", "done",
                                         delegations=[record])
        with sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3") as db:
            snapshot = json.loads(db.execute(
                "SELECT snapshot FROM turn_provenance WHERE turn=?", (turn,)).fetchone()[0])
        self.assertEqual([item["executionId"] for item in snapshot["delegations"]], ["ExecGamma"])
        self.assertEqual(snapshot["delegations"][0]["role"], "scout")
        self.assertEqual(snapshot["delegations"][0]["status"], "completed")
        # Receiving a result is not recorded as verification.
        self.assertNotIn("verified", snapshot["delegations"][0])


if __name__ == "__main__":
    unittest.main()

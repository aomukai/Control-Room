"""Tests for memory delivery/outcome accounting on conversation turns.

Requested (explicit memory tool call) and activated (host-provided excerpt)
deliveries are recorded separately; an answer citing a delivered memory is
evidence of use; confirmations are only recorded explicitly and never inferred
from delivery. Dream associations count confirmations, not delivered receipts.
"""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from memories import STATE_KINDS
from conversations import Conversations
from recall_tools import RecallTools

SCOPE = "a" * 32
CHAT = "c" * 32
TURN = "d" * 32
OTHER = "e" * 32
FIRST = "1" * 32
SECOND = "2" * 32


class FakeLibrary:
    def __init__(self, root):
        self.root = root

    def require_personal(self, scope):
        if scope != SCOPE:
            raise KeyError(scope)

    def state_path(self, scope, kind):
        prefix, suffix = STATE_KINDS[kind]
        return self.root / f"{prefix}{scope}{suffix}"

    def personal_ai(self):
        return {"id": SCOPE}

    @contextmanager
    def identity_guard(self, scope):
        yield None

    def identity(self, scope):
        return None

    def validate_recall_ids(self, scope, ids):
        if scope != SCOPE:
            raise KeyError(scope)
        for key in ids:
            if key not in (FIRST, SECOND, OTHER):
                raise ValueError("unknown memory")

    def capture(self, scope, value, *, operation_id=None, source="control-room", provenance=None):
        return {"id": str(operation_id)}

    @contextmanager
    def open(self, scope):
        if scope != SCOPE:
            raise KeyError(scope)
        yield self

    def recall(self, key):
        return {"id": key, "text": {FIRST: "first memory", SECOND: "second memory"}.get(key, ""),
                "added_time": "now"}

    def entry(self, store, first):
        return {"id": first["id"], "text": first["text"]}


class MemoryOutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.conversations = Conversations(FakeLibrary(self.root), self.root)
        self.addCleanup(self.conversations.close)

    def events(self, chat=CHAT, turn=TURN):
        with closing(sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT memory,kind,channel,detail FROM memory_events "
                "WHERE turn=? ORDER BY kind,channel,memory", (turn,))]

    def native(self, **provenance):
        self.conversations.begin_native(SCOPE, CHAT, TURN, "question", provenance=provenance or None)

    def test_requested_and_activated_deliveries_are_distinct_and_use_is_detected(self):
        self.native(retrievalIds=[FIRST])
        self.conversations.record_recall(SCOPE, CHAT, TURN, [SECOND], via="recall")
        self.conversations.record_recall(SCOPE, CHAT, TURN, [SECOND], via="inspect_memory")
        self.conversations.finish_native(SCOPE, CHAT, TURN, "complete",
                                         f"According to {SECOND} it worked.")

        events = {(e["memory"], e["kind"], e["channel"]) for e in self.events()}
        self.assertIn((FIRST, "activated", "excerpt"), events)
        self.assertIn((SECOND, "requested", "recall"), events)
        self.assertIn((SECOND, "requested", "inspect_memory"), events)
        self.assertIn((SECOND, "used", "answer_citation"), events)
        # Delivery alone is neither use nor confirmation.
        self.assertNotIn((FIRST, "used", "answer_citation"), events)
        self.assertFalse(any(e["kind"] == "confirmed" for e in self.events()))

        turn = self.conversations.read(SCOPE, CHAT)["turns"][0]
        self.assertEqual(set(turn["evidence"]), {FIRST, SECOND})
        self.assertEqual(set(turn["provenance"]["retrievalIds"]), {FIRST, SECOND})
        self.assertEqual(
            {(e["id"], e["kind"], e["channel"]) for e in turn["memoryEvents"]},
            {(FIRST, "activated", "excerpt"), (SECOND, "requested", "recall"),
             (SECOND, "requested", "inspect_memory"), (SECOND, "used", "answer_citation")},
        )

    def test_repeated_delivery_is_idempotent(self):
        self.native()
        self.conversations.record_recall(SCOPE, CHAT, TURN, [FIRST], via="recall")
        self.conversations.record_recall(SCOPE, CHAT, TURN, [FIRST], via="recall")
        self.assertEqual(len([e for e in self.events() if e["kind"] == "requested"]), 1)

    def test_confirmation_is_explicit_and_separate_from_delivery(self):
        self.native()
        self.conversations.record_recall(SCOPE, CHAT, TURN, [FIRST], via="recall")
        self.conversations.record_confirmation(
            SCOPE, CHAT, TURN, [FIRST, SECOND], channel="verifier", detail={"source": "check"})
        self.conversations.finish_native(SCOPE, CHAT, TURN, "complete", f"Used {FIRST}.")

        events = self.events()
        confirmed = [e for e in events if e["kind"] == "confirmed"]
        self.assertEqual({(e["memory"], e["channel"]) for e in confirmed},
                         {(FIRST, "verifier"), (SECOND, "verifier")})
        self.assertEqual(json.loads(confirmed[0]["detail"]), {"source": "check"})
        self.assertIn((FIRST, "used", "answer_citation"),
                      {(e["memory"], e["kind"], e["channel"]) for e in events})
        with self.assertRaises(KeyError):
            self.conversations.record_confirmation(SCOPE, CHAT, "9" * 32, [FIRST])

    def test_record_exchange_records_events_evidence_and_citations(self):
        chat = "f" * 32
        self.conversations.record_exchange(
            SCOPE, chat, "question", f"Used {FIRST}.",
            provenance={"origin": "chat", "model": "test", "retrievalIds": []},
            memory_events=[{"id": FIRST, "kind": "requested", "channel": "recall_memories"}])
        with closing(sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM turns WHERE chat=? ORDER BY rowid DESC LIMIT 1", (chat,)).fetchone()
            snapshot = json.loads(db.execute(
                "SELECT snapshot FROM turn_provenance WHERE turn=?", (row["id"],)).fetchone()[0])
            events = {(r["memory"], r["kind"], r["channel"]) for r in db.execute(
                "SELECT memory,kind,channel FROM memory_events WHERE turn=?", (row["id"],))}
        self.assertEqual(json.loads(row["evidence"]), [FIRST])
        self.assertEqual(snapshot["retrievalIds"], [FIRST])
        self.assertIn((FIRST, "requested", "recall_memories"), events)
        self.assertIn((FIRST, "used", "answer_citation"), events)
        self.assertEqual(self.conversations.read(SCOPE, chat)["turns"][-1]["memoryEvents"],
                         [{"id": FIRST, "kind": "requested", "channel": "recall_memories"},
                          {"id": FIRST, "kind": "used", "channel": "answer_citation"}])

    def test_recalled_excerpts_come_from_delivered_events_only(self):
        from memory_processing import MemoryProcessing
        self.native(retrievalIds=[FIRST])
        self.conversations.record_recall(SCOPE, CHAT, TURN, [SECOND], via="recall")
        self.conversations.record_recall(SCOPE, CHAT, TURN, [OTHER], via="inspect_memory")
        self.conversations.finish_native(SCOPE, CHAT, TURN, "complete", "done")
        processor = MemoryProcessing.__new__(MemoryProcessing)
        processor.conversations = self.conversations
        processor.library = self.conversations.library
        self.assertEqual(
            [(item["id"], item["text"]) for item in processor._recalled(SCOPE, TURN)],
            [(FIRST, "first memory"), (SECOND, "second memory")],
        )
    def test_recall_tools_reports_the_tool_that_delivered(self):
        class Stub:
            def memories(self, scope, query, limit, attribution=None):
                return [{"id": FIRST, "text": "first", "createdAt": "now"}]
            def inspect(self, scope, key, attribution=None):
                return {"id": key, "text": "memory"}
        calls = []
        tools = RecallTools(Stub(), SCOPE, lambda ids, tool: calls.append((tool, ids)))
        self.assertEqual(tools.call("recall", {"query": "x"}),
                         {"memories": [{"id": FIRST, "text": "first", "createdAt": "now"}]})
        self.assertEqual(tools.call("inspect_memory", {"id": FIRST}), {"memory": {"id": FIRST, "text": "memory"}})
        self.assertEqual(calls, [("recall", [FIRST]), ("inspect_memory", [FIRST])])

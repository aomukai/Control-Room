"""Tests for OMP delegation provenance and subagent-experience capture.

A delegated subagent execution lands in its own Mycelium experience with its
own provenance (execution id, parent execution/turn, role, core, configured and
observed model, objective, status, receipt), is queued through the normal
outbox/processing pipeline, and is idempotent per execution id.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from memories import STATE_KINDS
from conversations import Conversations, delegation_ids

SCOPE = "a" * 32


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
        with closing(sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3")) as db, db:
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
        with closing(sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3")) as db, db:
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
        with closing(sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3")) as db, db:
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
        with closing(sqlite3.connect(self.root / f"chat-{SCOPE}.sqlite3")) as db, db:
            snapshot = json.loads(db.execute(
                "SELECT snapshot FROM turn_provenance WHERE turn=?", (turn,)).fetchone()[0])
        self.assertEqual([item["executionId"] for item in snapshot["delegations"]], ["ExecGamma"])
        self.assertEqual(snapshot["delegations"][0]["role"], "scout")
        self.assertEqual(snapshot["delegations"][0]["status"], "completed")
        # Receiving a result is not recorded as verification.
        self.assertNotIn("verified", snapshot["delegations"][0])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.name == "posix", "OMP session traversal uses POSIX dir_fd and O_NOFOLLOW")
class OmpDelegationParserTest(unittest.TestCase):
    """Subagent executions are read from the OMP session store, per turn."""

    SID = "11111111-2222-3333-4444-555555555555"

    def setUp(self):
        from acp_runtime import _OmpDelegations
        self.parser = _OmpDelegations
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        parts = ("acp-profiles", "omp-card-test", "chat123", ".omp", "agent", "sessions", "--workspace--")
        self.dir = self.root.joinpath(*parts)
        self.dir.mkdir(parents=True)
        self.stem = "2026-12-15T09-00-00-000Z_" + self.SID
        self.art = self.dir / self.stem
        self.art.mkdir()

    def _jsonl(self, path, rows):
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    def _store(self):
        task_args = {"context": "workspace", "tasks": [
            {"name": "Alpha", "agent": "scout", "task": "find alpha"},
            {"name": "Beta", "agent": "scout", "task": "find beta"},
            {"name": "Gamma", "agent": "scout", "task": "find gamma"}]}
        rows = [
            # An earlier turn's task must not be attributed to this turn.
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "older"}]}},
            {"type": "message", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "call_old", "name": "task", "arguments": {
                    "tasks": [{"name": "Old", "agent": "scout", "task": "old objective"}]}}]}},
            {"type": "message", "message": {"role": "toolResult", "toolCallId": "call_old", "details": {
                "progress": [{"index": 0, "id": "Old", "agent": "scout", "modelRole": "smol",
                              "status": "completed"}]}}},
            # This turn.
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "now"}]}},
            {"type": "message", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "call_1", "name": "task", "arguments": task_args}]}},
            {"type": "message", "message": {"role": "toolResult", "toolCallId": "call_1", "details": {
                "results": [], "async": {"jobId": "Alpha"},
                "progress": [
                    {"index": 0, "id": "Alpha", "agent": "scout", "modelRole": "smol", "status": "pending"},
                    {"index": 1, "id": "Beta", "agent": "scout", "modelRole": "smol", "status": "pending"},
                    {"index": 2, "id": "Gamma", "agent": "scout", "modelRole": "smol", "status": "pending"}]}}},
            {"type": "message", "message": {"role": "toolResult", "toolCallId": "call_wait1", "details": {
                "op": "wait", "jobs": [
                    {"id": "Alpha", "type": "task", "status": "running", "durationMs": 100,
                     "resolvedModel": "ep/lfm3-1.7b:medium", "resolvedModelIdentity": "ep/lfm3-1.7b",
                     "resolvedThinkingLevel": "medium"},
                    {"id": "Beta", "type": "task", "status": "completed", "durationMs": 200,
                     "resolvedModel": "ep/lfm3-1.7b:medium", "resolvedModelIdentity": "ep/lfm3-1.7b"}]}}},
            {"type": "message", "message": {"role": "toolResult", "toolCallId": "call_wait2", "details": {
                "op": "wait", "jobs": [
                    {"id": "Alpha", "type": "task", "status": "failed", "durationMs": 250,
                     "resolvedModel": "ep/lfm3-1.7b:medium", "resolvedModelIdentity": "ep/lfm3-1.7b",
                     "errorText": '<task-result id="Alpha" agent="scout" status="failed (exit 1)">oops</task-result>'}]}}},
        ]
        self._jsonl(self.dir / (self.stem + ".jsonl"), rows)
        self._jsonl(self.art / "Alpha.jsonl", [
            {"type": "session", "id": "aaaaaaaa-0000-0000-0000-000000000001"},
            {"type": "message", "id": "sys", "message": {"role": "system", "content": [
                {"type": "text", "text": "SECRET SYSTEM PROMPT"}]}},
            {"type": "message", "id": "u1", "message": {"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>hidden reminder</system-reminder> assignment"}]}},
            {"type": "message", "id": "a1", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "found it"}, {"type": "toolCall", "name": "grep"}]}},
            {"type": "message", "id": "a1", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "found it"}]}},
        ])
        (self.art / "Beta.md").write_text("final report text", encoding="utf-8")

    def test_parallel_scouts_get_independent_records_and_transcripts(self):
        self._store()
        runs = self.parser(self.root, "omp-card-test", "chat123", self.SID).records()
        self.assertEqual([run["job"]["executionId"] for run in runs], ["Alpha", "Beta", "Gamma"])
        alpha, beta, gamma = runs
        # Alpha failed with exit 1 on the last wait snapshot.
        self.assertEqual(alpha["job"]["role"], "scout")
        self.assertEqual(alpha["job"]["modelRole"], "smol")
        self.assertEqual(alpha["job"]["toolCallId"], "call_1")
        self.assertEqual(alpha["job"]["status"], "failed")
        self.assertEqual(alpha["job"]["exitCode"], 1)
        self.assertEqual(alpha["job"]["durationMs"], 250)  # latest snapshot wins
        self.assertEqual(alpha["job"]["resolvedModel"], "ep/lfm3-1.7b:medium")
        self.assertEqual(alpha["job"]["observedIdentity"], "ep/lfm3-1.7b")
        self.assertEqual(alpha["question"], "find alpha")
        self.assertTrue(alpha["transcript"])
        self.assertEqual(alpha["observedSessionId"], "aaaaaaaa-0000-0000-0000-000000000001")
        self.assertIn("Assistant: found it [tool call] grep", alpha["answer"])
        self.assertIn("User: assignment", alpha["answer"])
        self.assertNotIn("SECRET SYSTEM PROMPT", alpha["answer"])
        self.assertNotIn("hidden reminder", alpha["answer"])
        self.assertEqual(alpha["answer"].count("Assistant: found it"), 1)
        # Beta completed; its transcript is missing, so its final report is kept.
        self.assertEqual(beta["job"]["status"], "completed")
        self.assertFalse(beta["transcript"])
        self.assertIn("final report text", beta["answer"])
        self.assertEqual(beta["job"]["durationMs"], 200)
        # Gamma never settled; nothing invented.
        self.assertEqual(gamma["job"]["status"], "pending")
        self.assertFalse(gamma["transcript"])
        self.assertEqual(gamma["answer"], "")
        self.assertIsNone(gamma["job"].get("resolvedModel"))

    def test_wrong_session_or_missing_store_returns_nothing(self):
        self._store()
        self.assertEqual(self.parser(self.root, "omp-card-test", "chat123", "9" * 36).records(), [])
        self.assertEqual(self.parser(self.root, "omp-card-other", "chat123", self.SID).records(), [])

    def test_settle_parses_task_result_statuses(self):
        from acp_runtime import _settle
        self.assertEqual(_settle("completed"), ("completed", None))
        self.assertEqual(_settle("failed (exit 1)"), ("failed", 1))
        self.assertEqual(_settle("aborted"), ("aborted", None))


class DelegateRecallPolicyTest(unittest.TestCase):
    """Inherited scout recall is gated by the delegate card's own memory consent."""

    class _Agent:
        def __init__(self, destination):
            self.destination = destination

        def memory_destination(self, provider):
            return self.destination

    class _Agents:
        def __init__(self, destination):
            self.destination = destination

        def card_runtime(self, card, required=True):
            return DelegateRecallPolicyTest._Agent(self.destination)

    class _Presets:
        def __init__(self, agents, cards):
            self.agents = agents
            self.cards = cards

        def lookup(self, card_id):
            if card_id not in self.cards:
                raise KeyError(card_id)
            return self.cards[card_id]

    class _Access:
        def __init__(self, decisions):
            self.decisions = decisions

        def allowed(self, destination, grant=None, *, card_id=None):
            return self.decisions.get(card_id) == "allow"

    def _config(self, delegate="d" * 32):
        return {"cardId": "p" * 32, "delegations": {"smol": {
            "endpoint": "e" * 32, "model": "lfm3-1.7b",
            "delegateId": delegate, "delegateName": "LFM3 1.7B・Local"}}}

    def _denied(self, decision, destination=("cli:x", "lbl"), cards=None):
        from acp_runtime import _delegate_recall_denied
        cards = {("d" * 32): {"id": "d" * 32}} if cards is None else cards
        presets = self._Presets(self._Agents(destination), cards)
        access = self._Access({("d" * 32): decision})
        return _delegate_recall_denied(self._config(), presets, access)

    def test_allowed_delegate_inherits_recall(self):
        self.assertEqual(self._denied("allow"), [])

    def test_explicit_deny_blocks_inherited_recall(self):
        self.assertEqual(self._denied("deny"), ["card-" + "d" * 32 + "/lfm3-1.7b"])

    def test_undecided_delegate_is_denied_by_default(self):
        self.assertEqual(self._denied(None), ["card-" + "d" * 32 + "/lfm3-1.7b"])

    def test_local_only_delegate_needs_no_consent(self):
        self.assertEqual(self._denied(None, destination=None), [])

    def test_missing_delegate_card_stays_denied(self):
        from acp_runtime import _delegate_recall_denied
        presets = self._Presets(self._Agents(("cli:x", "lbl")), {})
        access = self._Access({("d" * 32): "allow"})
        self.assertEqual(_delegate_recall_denied(self._config(), presets, access), ["card-" + "d" * 32 + "/lfm3-1.7b"])

    def test_same_card_and_missing_access_service(self):
        from acp_runtime import _delegate_recall_denied
        presets = self._Presets(self._Agents(("cli:x", "lbl")), {("p" * 32): {"id": "p" * 32}})
        self.assertEqual(_delegate_recall_denied(self._config(delegate="p" * 32), presets, self._Access({})), [])
        self.assertEqual(_delegate_recall_denied(self._config(), presets, None), ["card-" + "d" * 32 + "/lfm3-1.7b"])

    def test_two_cards_on_the_same_endpoint_with_different_consent(self):
        from acp_runtime import _delegate_recall_denied
        allowed, denied_id = "a" * 32, "b" * 32
        config = {"cardId": "p" * 32, "delegations": {
            "smol": {"endpoint": "e" * 32, "model": "lfm3-1.7b", "delegateId": allowed, "delegateName": "A"},
            "task": {"endpoint": "e" * 32, "model": "lfm3-1.7b", "delegateId": denied_id, "delegateName": "B"},
        }}
        cards = {allowed: {"id": allowed}, denied_id: {"id": denied_id}}
        presets = self._Presets(self._Agents(("cli:x", "lbl")), cards)
        access = self._Access({allowed: "allow", denied_id: "deny"})
        self.assertEqual(_delegate_recall_denied(config, presets, access),
                         ["card-" + denied_id + "/lfm3-1.7b"])

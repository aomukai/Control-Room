"""The mind-scoped Active Tasks feed and readable saved-chat discovery.

One feed answers what a mind currently has in flight, independent of the IDE's
own workspace: a live runtime session holds a running turn and its approval
requests, while a saved decision or a pending continuation is a durable fact a
reader follows through the store. Both halves are merged by turn id, so the IDE
can show running and waiting work in one list — and conversation discovery
returns the readable first question of a chat
instead of the truncated provider-prefixed title it stored.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from conversations import Conversations, delegation_ids, decision_id, readable_title
from memories import STATE_KINDS
from host import ACTIVE_TASKS_ROUTE, NATIVE_ROUTE, Handler, active_task_feed
from native_runtime import Runtime
from workspaces import Workspaces

SCOPE = "a" * 32
OTHER = "b" * 32
CHAT = "c" * 32
TASK_KEYS = {"id", "conversationId", "turnId", "title", "question", "workspaceId",
             "workspaceName", "presetId", "runtimeId", "core", "origin", "states",
             "created", "updated", "live", "decisionId"}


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


class Store(Conversations):
    """The real schema and read path on a temp file, without the host's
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


class StubRuntimes:
    """A live registry whose sessions the test supplies directly.

    It deliberately ignores the requested scope: the feed must exclude a
    session that belongs to another mind rather than trust the registry."""

    def __init__(self, sessions=()):
        self.sessions = list(sessions)

    def active_sessions(self, scope):
        return list(self.sessions)

    def owns(self, scope, turn):
        """No live session holds a turn the stub was not given, so the native
        route takes its durable-decision path (see host.orphan_decision)."""
        return None


def session(turn, *, mycelium=SCOPE, conversation=CHAT, workspace="ws", status="running",
            approvals=(), created="2026-02-01T00:00:00+00:00", origin="ide"):
    """One live runtime session row, shaped as AgentRuntimes.active_sessions
    reports it."""
    return {"turnId": turn, "mycelium": mycelium, "conversationId": conversation,
            "workspaceId": workspace, "path": "/tmp/ws", "status": status,
            "created": created, "approvals": list(approvals), "origin": origin}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ws = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.ws.cleanup)
        self.scope, self.chat = SCOPE, CHAT
        self.path = str(Path(self.ws.name).resolve())
        self.store = Store(self.tmp.name, self.scope)
        # The real registry the host hands the feed: one granted directory.
        self.workspaces = Workspaces([self.path])
        self.workspace = self.workspaces.list()[0]
        self.key, self.name = self.workspace["id"], self.workspace["name"]

    def seed(self, turn, *, chat=None, question="Q", created="2026-01-01T00:00:00+00:00",
             core="native", owner=None, state="complete", continuation=None, snapshot=None):
        """One durable turn, as the host's start entry point would leave it."""
        chat = chat or self.chat
        with self.store.db(self.scope) as db:
            db.execute("INSERT OR IGNORE INTO chats VALUES (?,?,?)",
                       (chat, "Codex · " + question, created))
            db.execute("INSERT OR IGNORE INTO chat_kinds VALUES (?,'native')", (chat,))
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture,"
                       "continuation_owner,continuation) VALUES(?,?,?,?,?,?,0,?,?)",
                       (turn, chat, created, question, core, state, owner, continuation))
            db.execute("INSERT OR IGNORE INTO native_details VALUES (?,NULL)", (turn,))
            if snapshot is not None:
                db.execute("INSERT OR REPLACE INTO turn_provenance(turn,snapshot) VALUES(?,?)",
                           (turn, json.dumps(snapshot)))
        return turn

    def feed(self, sessions=(), workspaces=None):
        return active_task_feed(self.scope, StubRuntimes(sessions), self.store, workspaces)

    def task(self, payload, turn):
        found = [task for task in payload["tasks"] if task["turnId"] == turn]
        self.assertEqual(len(found), 1, f"expected exactly one entry for {turn}")
        return found[0]


class FeedTest(Base):
    """The merged feed: live sessions and durable facts, one entry per turn."""

    def test_a_live_session_of_this_scope_is_one_running_entry(self):
        self.seed("1" * 32, question="Fix the parser bug")
        payload = self.feed([session("1" * 32, workspace=self.key),
                             session("9" * 32, mycelium=OTHER, conversation="d" * 32)],
                            workspaces=self.workspaces)
        self.assertEqual(payload["count"], 1)
        task = self.task(payload, "1" * 32)
        self.assertEqual(set(task), TASK_KEYS)
        self.assertEqual(task["states"], ["running"])
        self.assertEqual(task["workspaceId"], self.key)
        self.assertEqual(task["workspaceName"], self.name)
        self.assertEqual(task["title"], "Fix the parser bug")
        self.assertEqual(task["origin"], "ide")
        self.assertIsNone(task["presetId"])
        self.assertIsNone(task["runtimeId"])

    def test_a_live_turn_with_no_durable_row_is_still_reported(self):
        payload = self.feed([session("8" * 32, created="2026-04-01T00:00:00+00:00")])
        task = self.task(payload, "8" * 32)
        self.assertEqual(task["states"], ["running"])
        self.assertEqual(task["workspaceId"], "ws")
        self.assertEqual(task["created"], "2026-04-01T00:00:00+00:00")

    def test_a_workspace_the_registry_no_longer_holds_has_no_name(self):
        payload = self.feed([session("1" * 32, workspace="revoked")], self.workspaces)
        task = self.task(payload, "1" * 32)
        self.assertEqual(task["workspaceId"], "revoked")
        self.assertIsNone(task["workspaceName"])

    def test_an_approval_request_adds_the_approval_state(self):
        self.seed("1" * 32)
        payload = self.feed([session("1" * 32, status="approval", approvals=("req-1",))])
        self.assertEqual(self.task(payload, "1" * 32)["states"], ["approval", "running"])

    def test_a_pending_decision_is_a_decision_and_a_snapshot_is_a_checkpoint(self):
        self.seed("1" * 32)
        self.store.record_decision(self.scope, self.chat, "1" * 32, "Which file?",
                                   continuation={"checkpoint": "digest"})
        self.seed("2" * 32)
        self.store.record_decision(self.scope, self.chat, "2" * 32, "Ship it?")
        payload = self.feed()
        resumed = self.task(payload, "1" * 32)
        self.assertEqual(resumed["states"], ["decision", "checkpoint"])
        self.assertEqual(resumed["question"], "Q")
        self.assertEqual(resumed["origin"], "ide")
        self.assertEqual(self.task(payload, "2" * 32)["states"], ["decision"])

    def test_a_pending_decision_reports_its_id_and_is_not_live(self):
        turn = self.seed("1" * 32)
        decision = self.store.record_decision(self.scope, self.chat, turn, "Which file?")
        task = self.task(self.feed(), turn)
        self.assertEqual(task["decisionId"], decision)
        self.assertFalse(task["live"])

    def test_a_live_turn_reports_itself_live_and_holds_no_decision(self):
        turn = self.seed("1" * 32)
        task = self.task(self.feed([session(turn)]), turn)
        self.assertIsNone(task["decisionId"])
        self.assertTrue(task["live"])

    def test_a_resolved_decision_leaves_the_feed(self):
        self.seed("1" * 32)
        answered = self.store.record_decision(self.scope, self.chat, "1" * 32, "Which file?")
        self.store.mark_decision_answered(self.scope, "1" * 32, answered, "f" * 32)
        self.seed("2" * 32)
        cancelled = self.store.record_decision(self.scope, self.chat, "2" * 32, "Ship it?")
        self.store.mark_decision_cancelled(self.scope, "2" * 32, cancelled, "Not now.")
        self.assertEqual(self.feed()["tasks"], [])

    def test_a_pending_continuation_is_a_checkpoint_and_its_owner_sets_origin(self):
        self.seed("1" * 32, continuation="pending", owner="host")
        self.seed("2" * 32, continuation="pending", owner="caller")
        payload = self.feed()
        host = self.task(payload, "1" * 32)
        self.assertEqual(host["states"], ["checkpoint"])
        self.assertEqual(host["origin"], "ide")
        caller = self.task(payload, "2" * 32)
        self.assertEqual(caller["states"], ["checkpoint"])
        self.assertEqual(caller["origin"], "mercury")

    def test_a_scopeless_mercury_task_appears_without_a_workspace(self):
        self.seed("1" * 32, continuation="pending", owner="caller",
                  snapshot={"profile": "conversation", "runtime": "omp", "presetId": "p" * 32})
        self.seed("2" * 32, continuation="pending", owner="host",
                  snapshot={"profile": "conversation"})
        payload = self.feed()
        task = self.task(payload, "1" * 32)
        self.assertEqual(task["origin"], "mercury")
        self.assertIsNone(task["workspaceId"])
        self.assertEqual(task["runtimeId"], "omp")
        self.assertEqual(task["presetId"], "p" * 32)
        self.assertEqual(self.task(payload, "2" * 32)["origin"], "mercury")

    def test_a_recorded_delegation_is_never_live_work(self):
        """The recorded status is a single report the host read when the parent
        turn committed, and nothing revisits it: a non-terminal one must not hold
        a finished execution in the feed forever."""
        self.seed("1" * 32)
        for execution, status in (("exec-running", "running"), ("exec-done", "completed")):
            self.store.record_delegation(
                self.scope, self.chat, "1" * 32,
                {"executionId": execution, "role": "scout", "status": status, "workspace": "ws"},
                question="Explore the repo")
        self.assertEqual(self.feed()["tasks"], [])
        # Both executions stay discoverable as the conversations they are.
        chat = delegation_ids("exec-running")[0]
        self.assertEqual(self.store.chat_details(self.scope, [chat])[chat]["status"], "delegated")

    def test_the_feed_is_sorted_newest_first_and_counted(self):
        self.seed("1" * 32, created="2026-01-05T00:00:00+00:00", continuation="pending")
        self.seed("2" * 32, created="2026-03-05T00:00:00+00:00", continuation="pending")
        self.seed("3" * 32, created="2026-02-05T00:00:00+00:00", continuation="pending")
        payload = self.feed()
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["count"], len(payload["tasks"]))
        self.assertEqual([task["turnId"] for task in payload["tasks"]],
                         ["2" * 32, "3" * 32, "1" * 32])


class RouteTest(Base):
    """The HTTP route: the exact contract the IDE panel is coded against."""

    def handler(self, sessions=(), command="GET", workspaces=None):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            library=self.store.library, conversations=self.store,
            agents=StubRuntimes(sessions),
            workspaces=self.workspaces if workspaces is None else workspaces)
        handler.json = Mock()
        handler.command = command
        return handler

    def route(self, handler, scope=SCOPE):
        path = f"/api/mycelia/{scope}/active-tasks"
        handler.active_tasks(ACTIVE_TASKS_ROUTE.fullmatch(path), SimpleNamespace(path=path))

    def test_get_returns_the_feed_and_the_route_rejects_other_methods(self):
        self.seed("1" * 32, question="Fix the parser bug")
        handler = self.handler([session("1" * 32)])
        self.route(handler)
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"count", "tasks"})
        self.assertEqual(set(payload["tasks"][0]), TASK_KEYS)
        self.assertEqual(payload["tasks"][0]["states"], ["running"])

        with self.assertRaises(KeyError):
            self.route(self.handler(command="POST"))

    def test_the_real_registry_names_granted_workspaces_and_tolerates_missing_ones(self):
        """The production failure: the route got a Workspaces registry, not a
        dict. Both the durable snapshot's workspace and a live session's stale id
        must come back named or None without raising."""
        self.seed("1" * 32, continuation="pending", snapshot={"workspace": self.key})
        handler = self.handler([session("2" * 32, workspace="revoked")])
        self.route(handler)
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 2)
        self.assertEqual(self.task(payload, "1" * 32)["workspaceName"], self.name)
        self.assertIsNone(self.task(payload, "2" * 32)["workspaceName"])

    def test_another_mind_is_not_readable_through_this_route(self):
        with self.assertRaises(KeyError):
            self.route(self.handler(), scope=OTHER)

    def test_cancelling_an_orphan_decision_through_its_own_route_empties_the_feed(self):
        """The reported symptom's fix: a decision whose runtime session did not
        survive a restart has no live session to cancel, so the IDE cancels it
        through the native route, and the next feed read no longer holds it."""
        turn = self.seed("1" * 32)
        self.store.record_decision(self.scope, self.chat, turn, "Which file?")
        self.assertEqual(self.feed()["count"], 1)
        handler = self.handler(command="POST")
        handler.body = lambda *args, **kwargs: {}
        path = f"/api/mycelia/{SCOPE}/native/{turn}/cancel"
        handler.native(NATIVE_ROUTE.fullmatch(path), SimpleNamespace(path=path))
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(self.feed()["tasks"], [])


class SavedChatsTest(Base):
    """Conversation discovery: the readable question, its last activity, state
    and origin, plus a delegation execution discoverable by its workspace."""

    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.tmp.name, conversations=self.store)
        with self.runtime._conversation_db() as db:
            self.runtime._initialize_db(db)
            db.execute("INSERT INTO conversations(id,mycelium,workspace,path,thread_id) "
                       "VALUES (?,?,?,?,NULL)", (self.chat, self.scope, "ws", self.path))

    def saved(self, workspace="ws"):
        return self.runtime.saved_chats(self.scope, workspace, self.path,
                                        provider="configured", model=None)

    def test_a_stored_truncated_title_yields_the_full_first_question(self):
        question = "Rewrite the checkpoint verifier so a restart never resumes a stale handover"
        self.seed("1" * 32, question=question, created="2026-05-01T00:00:00+00:00")
        self.seed("2" * 32, question="A later follow-up", created="2026-05-02T00:00:00+00:00")
        with self.store.db(self.scope) as db:  # the truncated provider-prefixed title
            db.execute("UPDATE chats SET title=? WHERE id=?", ("Codex · " + "x" * 44, self.chat))
        rows = self.saved()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(set(row), {"id", "title", "created", "updated", "status", "origin",
                                    "activeSessionId"})
        self.assertEqual(row["id"], self.chat)
        self.assertEqual(row["title"], question)
        self.assertEqual(row["updated"], "2026-05-02T00:00:00+00:00")
        self.assertEqual(row["status"], "saved")
        self.assertEqual(row["origin"], "ide")
        self.assertIsNone(row["activeSessionId"])

    def test_a_pending_decision_reports_the_decision_status(self):
        self.seed("1" * 32)
        self.store.record_decision(self.scope, self.chat, "1" * 32, "Which file?")
        self.assertEqual(self.saved()[0]["status"], "decision")

    def test_a_delegation_execution_is_discoverable_by_its_workspace(self):
        self.seed("1" * 32, question="Parent task")
        chat, _ = delegation_ids("exec-1")
        self.store.record_delegation(
            self.scope, self.chat, "1" * 32,
            {"executionId": "exec-1", "role": "scout", "status": "running", "workspace": "ws"},
            question="Explore the repository layout")
        rows = {row["id"]: row for row in self.saved()}
        self.assertIn(chat, rows)
        self.assertEqual(rows[chat]["status"], "delegated")
        self.assertEqual(rows[chat]["origin"], "delegation")
        self.assertEqual(rows[chat]["title"], "Explore the repository layout")

    def test_a_readable_title_strips_only_the_provider_prefix(self):
        self.assertEqual(readable_title("", "Codex · " + "x" * 44), "x" * 44)
        self.assertEqual(readable_title("", "Plain stored title"), "Plain stored title")
        self.assertEqual(readable_title("  Ask   me\nanything ", "ignored"),
                         "Ask me anything")


if __name__ == "__main__":
    unittest.main()

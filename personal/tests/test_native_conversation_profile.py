"""The conversation profile: host-resolved, scopeless identity, granted execution.

A conversation (the Mercury runtime) is resolved by the host, never by the
agent: an explicit ``profile`` narrows a turn to a conversation and can never
widen one back into a workspace agent. Its durable binding stays scopeless —
the conversation's identity is not its execution scope — and its only path to a
workspace is this mind's recorded execution grant, keyed by conversation and
re-read on every turn. A rollover continues the same conversation id, so a
legitimate handover keeps the grant; a different conversation never inherits
one, and a restart rebuilds both the profile and the execution scope from the
continuation snapshot.

Mycelium is not installed in this workspace, so the real Library, sealed
checkpoints and grant rows are exercised through the runtime's own sqlite path
with a stub library and a stubbed ``_sealed_checkpoint``.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from acp_runtime import AgentRuntimes
from host import NATIVE_ROUTE, Handler
from memories import InputError
from native_runtime import CONVERSATION_PROFILE, _Session
from tests.test_pending_decisions import Library, RuntimeBase

ENTRY = {"id": "e" * 32, "text": "Assistant: the granted workspace is personal/."}


class RecallLibrary(Library):
    """The store's library surface, plus the entries a conversation may recall.

    ``inspect`` records every lookup and refuses an id this scope does not hold,
    so a test can prove the runtime resolved exactly the selection it was given
    and skipped the rest."""

    def __init__(self, scope, entries=None):
        super().__init__(scope)
        self.entries = dict(entries or {})
        self.looked_up = []

    def memories(self, scope, query, limit=4):
        self.require_personal(scope)
        return []

    def inspect(self, scope, entry_id):
        self.require_personal(scope)
        self.looked_up.append(entry_id)
        return self.entries[entry_id]


class RuntimeConversations(RuntimeBase):
    """A live native runtime on a recall-aware store, with a second workspace to
    prove a grant is compared, never just accepted."""

    def setUp(self):
        super().setUp()
        self.store.library = RecallLibrary(self.scope)
        self.other = TemporaryDirectory()
        self.addCleanup(self.other.cleanup)
        self.other_path = str(Path(self.other.name).resolve())

    # -- fixtures -----------------------------------------------------------

    def conversation(self, chat, *, profile=CONVERSATION_PROFILE, workspace="", path=""):
        """One durable conversation row, scopeless unless a test says otherwise.

        The transcript (``chats``/``chat_kinds``) lives in the conversation
        store and the runtime's own binding in its database, exactly as the two
        entry points write them."""
        self.chat_kind(chat, "native", "T")
        with self.runtime._conversation_db() as db:
            self.runtime._initialize_db(db)
            db.execute("INSERT INTO conversations(id,mycelium,workspace,path,thread_id,profile) "
                       "VALUES (?,?,?,?,NULL,?)", (chat, self.scope, workspace, path, profile))
        return chat

    def foreign_chat(self, chat):
        """A chat of another kind: a native grant may never attach to it."""
        return self.chat_kind(chat, "chatgpt-import", "Imported")

    def chat_kind(self, chat, kind, title):
        with self.store.db(self.scope) as db:
            db.execute("INSERT OR IGNORE INTO chats VALUES (?,?,?)", (chat, title, "now"))
            db.execute("INSERT OR IGNORE INTO chat_kinds VALUES (?,?)", (chat, kind))
        return chat

    def row(self, chat):
        with self.runtime._conversation_db() as db:
            return db.execute("SELECT mycelium, workspace, path, thread_id, profile FROM conversations "
                              "WHERE id=?", (chat,)).fetchone()

    def provenance(self, chat, turn):
        return {item["id"]: item for item in self.store.read(self.scope, chat)["turns"]}[turn]["provenance"]

    def paused(self, chat, turn_id, *, profile=CONVERSATION_PROFILE, workspace="ws", resume=None):
        """A live conversation checkpoint that stopped for the user."""
        turn = _Session(turn_id, self.scope, workspace, self.workspace_path, chat, None)
        turn.status, turn.rollover_enabled, turn.rollover_saved = "completed", True, True
        turn.resume = {"runtime_id": "codex", "provider": "configured", "memory_grant": None,
                       "profile": profile, **(resume or {})}
        self.runtime._sessions[turn.id] = turn
        self.store.seed(chat, turn.id, state="running")
        self.accept(turn, ask_user="Which file should I change?")
        self.finish(turn)
        return turn

    def restarted(self):
        """A fresh runtime on the same store: what a host restart leaves."""
        runtime = type(self.runtime)(self.tmp.name, conversations=self.store)
        runtime._sealed_checkpoint = lambda session, workspace, read=False: "body"
        runtime._run = lambda *args, **kwargs: None
        runtime._recall_access = lambda *args: (True, None, None)
        return runtime


class ProfileResolutionTest(RuntimeConversations):
    """The host resolves the profile; the agent never widens it."""

    def test_a_workspace_less_start_stays_the_ide_agent(self):
        report = self.runtime.start(self.scope, None, None, None, "hello", [])
        chat = report["conversationId"]
        self.assertEqual(self.row(chat)[4], "ide")
        provenance = self.provenance(chat, report["sessionId"])
        self.assertEqual(provenance["profile"], "ide")
        self.assertNotIn("workspace", provenance)
        self.assertNotIn("executionGrant", provenance)

    def test_an_explicit_ide_profile_is_accepted_and_anything_else_refused(self):
        report = self.runtime.start(self.scope, None, None, None, "hello", [], profile="ide")
        self.assertEqual(self.row(report["conversationId"])[4], "ide")
        with self.assertRaisesRegex(ValueError, "only be narrowed to a conversation"):
            self.runtime.start(self.scope, None, None, None, "hello", [], profile="workspace")

    def test_a_conversation_is_scopeless_and_durable(self):
        report = self.runtime.start(self.scope, None, None, None, "hello", [],
                                    profile=CONVERSATION_PROFILE)
        chat = report["conversationId"]
        self.assertEqual(self.row(chat)[1:3], ("", ""))
        self.assertEqual(self.row(chat)[4], CONVERSATION_PROFILE)
        self.assertEqual(self.runtime._sessions[report["sessionId"]].profile, CONVERSATION_PROFILE)
        provenance = self.provenance(chat, report["sessionId"])
        self.assertEqual(provenance["profile"], CONVERSATION_PROFILE)
        self.assertNotIn("workspace", provenance)
        self.assertNotIn("executionGrant", provenance)

    def test_a_legacy_row_without_a_profile_still_resolves_to_the_ide_agent(self):
        report = self.runtime.start(self.scope, "ws", self.workspace_path, self.chat, "hello", [])
        self.assertIsNone(self.row(self.chat)[4])
        self.assertEqual(self.runtime._sessions[report["sessionId"]].profile, "ide")

    def test_a_stored_profile_is_fixed_for_the_conversation(self):
        chat = self.conversation("1" * 32)
        with self.assertRaisesRegex(ValueError, "Start a new conversation to change profile"):
            self.runtime.start(self.scope, None, None, chat, "hello", [])


class RecallSelectionTest(RuntimeConversations):
    """A conversation's per-turn recall selection is validated, then resolved."""

    def test_recall_ids_are_refused_outside_a_conversation(self):
        for recall in (["a" * 32], "a" * 32, ["A" * 32], ["a" * 32] * 17):
            with self.subTest(recall=recall):
                with self.assertRaisesRegex(ValueError, "Recall ids are only valid"):
                    self.runtime.start(self.scope, None, None, None, "hello", [], recall_ids=recall)

    def test_a_conversation_may_select_recall_ids(self):
        chat = self.conversation("1" * 32)
        report = self.runtime.start(self.scope, None, None, chat, "hello", [],
                                    profile=CONVERSATION_PROFILE, recall_ids=[ENTRY["id"], ENTRY["id"]])
        session = self.runtime._sessions[report["sessionId"]]
        self.assertEqual(session.recall_ids, (ENTRY["id"],))

    def test_only_the_resolved_entries_are_injected(self):
        self.store.library.entries[ENTRY["id"]] = ENTRY
        session = _Session("a" * 32, self.scope, "", "", self.chat, None)
        session.recall_ids = (ENTRY["id"], "f" * 32)
        block = self.runtime._turn_recall(session)
        self.assertEqual(self.store.library.looked_up, [ENTRY["id"], "f" * 32])
        payload = json.loads(block.split("\n", 1)[1])
        self.assertEqual(payload, {"myceliumId": self.scope, "recollections": [ENTRY]})

    def test_nothing_is_injected_without_a_selection_or_a_resolution(self):
        session = _Session("a" * 32, self.scope, "", "", self.chat, None)
        self.assertIsNone(self.runtime._turn_recall(session))
        session.recall_ids = ("f" * 32,)
        self.assertIsNone(self.runtime._turn_recall(session))
        self.runtime._conversations = None
        session.recall_ids = (ENTRY["id"],)
        self.assertIsNone(self.runtime._turn_recall(session))


class ExecutionGrantTest(RuntimeConversations):
    """The grant is one conversation's only path to a workspace."""

    def test_the_grant_round_trips_on_the_real_schema(self):
        chat = self.conversation("1" * 32)
        first = self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "read")
        self.assertEqual((first["workspaceId"], first["mode"]), ("ws", "read"))
        second = self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        self.assertEqual(second["mode"], "write")
        with self.store.db(self.scope) as db:
            rows = db.execute("SELECT count(*) FROM execution_grants WHERE scope=? AND conversation=?",
                              (self.scope, chat)).fetchone()[0]
        self.assertEqual(rows, 1)
        self.assertTrue(self.store.clear_grant(self.scope, chat))
        self.assertIsNone(self.store.grant(self.scope, chat))
        self.assertFalse(self.store.clear_grant(self.scope, chat))

    def test_a_malformed_or_ineligible_grant_is_refused(self):
        chat = self.conversation("1" * 32)
        for args, message in (
            (("XYZ", "ws", self.workspace_path, "read"), "Invalid conversation"),
            ((chat, "ws", self.workspace_path, "rw"), "Invalid execution grant mode"),
            ((chat, "", self.workspace_path, "read"), "Invalid execution grant workspace"),
            ((chat, "ws", "", "read"), "Invalid execution grant workspace"),
            (("f" * 32, "ws", self.workspace_path, "read"), "Unknown conversation for this Mycelium"),
            ((self.foreign_chat("2" * 32), "ws", self.workspace_path, "read"),
             "Unknown conversation for this Mycelium"),
        ):
            with self.subTest(args=args):
                with self.assertRaisesRegex(InputError, message):
                    self.store.set_grant(self.scope, *args)

    def test_a_granted_conversation_executes_but_stays_scopeless(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        report = self.runtime.start(self.scope, "ws", self.workspace_path, chat, "hello", [],
                                    profile=CONVERSATION_PROFILE)
        session = self.runtime._sessions[report["sessionId"]]
        self.assertEqual((session.workspace, session.grant["mode"]), ("ws", "write"))
        self.assertEqual(self.row(chat)[1:3], ("", ""))
        provenance = self.provenance(chat, report["sessionId"])
        self.assertEqual(provenance["workspace"], "ws")
        self.assertEqual(provenance["executionGrant"], {"workspaceId": "ws", "mode": "write"})

    def test_a_conversation_naming_an_ungranted_or_changed_workspace_is_refused(self):
        chat = self.conversation("1" * 32)
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            self.runtime.start(self.scope, "ws", self.workspace_path, chat, "hello", [],
                               profile=CONVERSATION_PROFILE)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        with self.assertRaisesRegex(ValueError, "execution grant changed"):
            self.runtime.start(self.scope, "other", self.other_path, chat, "hello", [],
                               profile=CONVERSATION_PROFILE)

    def test_a_grant_never_applies_to_another_conversation(self):
        owner, other = self.conversation("1" * 32), self.conversation("2" * 32)
        self.store.set_grant(self.scope, owner, "ws", self.workspace_path, "write")
        self.assertIsNone(self.store.grant(self.scope, other))
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            self.runtime.start(self.scope, "ws", self.workspace_path, other, "hello", [],
                               profile=CONVERSATION_PROFILE)


class ConversationRolloverTest(RuntimeConversations):
    """A handover continues the same conversation, so it keeps its grant."""

    def test_answering_a_paused_conversation_keeps_the_execution_scope(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        paused = self.paused(chat, "b" * 32)
        decision = self.store.decision(self.scope, paused.id)
        self.assertEqual(decision["state"], "pending")
        report = self.runtime.answer_decision(self.scope, paused.id, decision["id"], "Change host.py.")
        successor = report["sessionId"]
        self.assertEqual(report["conversationId"], chat)
        session = self.runtime._sessions[successor]
        self.assertEqual((session.profile, session.conversation), (CONVERSATION_PROFILE, chat))
        self.assertEqual((session.workspace, session.grant["mode"]), ("ws", "write"))
        self.assertEqual(session.predecessor, paused.id)
        self.assertEqual(self.store.decision(self.scope, paused.id)["state"], "answered")
        self.assertEqual(self.row(chat)[1:3], ("", ""))
        provenance = self.provenance(chat, successor)
        self.assertEqual(provenance["profile"], CONVERSATION_PROFILE)
        self.assertEqual(provenance["predecessor"], paused.id)
        self.assertEqual(provenance["executionGrant"], {"workspaceId": "ws", "mode": "write"})


class ConversationRestartTest(RuntimeConversations):
    """A pause outlives the process: the snapshot rebuilds profile and scope."""

    def test_a_conversation_recovers_its_profile_and_execution_scope(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        paused = self.paused(chat, "b" * 32)
        runtime = self.restarted()
        recovered = runtime._recovered_predecessor(self.scope, chat, self.store.decision(self.scope, paused.id)["id"])
        self.assertIsNotNone(recovered)
        self.assertEqual((recovered.profile, recovered.conversation), (CONVERSATION_PROFILE, chat))
        self.assertEqual((recovered.workspace, recovered.path), ("ws", self.workspace_path))
        decision = self.store.decision(self.scope, paused.id)
        report = runtime.answer_decision(self.scope, paused.id, decision["id"], "Change host.py.")
        successor = runtime._sessions[report["sessionId"]]
        self.assertEqual((successor.profile, successor.workspace, successor.grant["mode"]),
                         (CONVERSATION_PROFILE, "ws", "write"))
        self.assertEqual(self.row(chat)[1:3], ("", ""))

    def test_an_ide_pause_without_a_profile_in_its_snapshot_recovers_as_ide(self):
        paused = self.paused(self.chat, "b" * 32, profile=None, resume={"profile": None})
        runtime = self.restarted()
        recovered = runtime._recovered_predecessor(self.scope, self.chat,
                                                   self.store.decision(self.scope, paused.id)["id"])
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.profile, "ide")
        self.assertEqual((recovered.workspace, recovered.path), ("ws", self.workspace_path))

    def test_a_changed_profile_row_no_longer_recovers(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        paused = self.paused(chat, "b" * 32)
        with self.runtime._conversation_db() as db:
            db.execute("UPDATE conversations SET profile='ide' WHERE id=?", (chat,))
        runtime = self.restarted()
        self.assertIsNone(runtime._recovered_predecessor(
            self.scope, chat, self.store.decision(self.scope, paused.id)["id"]))


class GrantRouteTest(RuntimeConversations):
    """The headless grant route sets, reads and revokes one conversation's grant."""

    def handler(self, command, payload=None):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            library=self.store.library, conversations=self.store,
            workspaces=SimpleNamespace(root=lambda key: {"ws": Path(self.workspace_path)}[key]))
        handler.json = Mock()
        handler.command = command
        handler.body = lambda required, optional=(): payload
        return handler

    def route(self, command, chat, payload=None):
        """Drive the real grant route, returning the (status, body) it answered."""
        handler = self.handler(command, payload)
        path = f"/api/mycelia/{self.scope}/native/{chat}/grant"
        handler.native(NATIVE_ROUTE.fullmatch(path), SimpleNamespace(path=path, query=""))
        return handler.json.call_args.args

    def test_the_grant_route_sets_reads_and_revokes(self):
        chat = self.conversation("1" * 32)
        status, payload = self.route("POST", chat, {"workspaceId": "ws", "mode": "write"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["grant"]["mode"], "write")
        self.assertEqual(payload["grant"]["path"], self.workspace_path)
        self.assertEqual(self.route("GET", chat)[1]["grant"]["workspaceId"], "ws")
        self.assertEqual(self.route("DELETE", chat)[1], {"revoked": True})
        self.assertEqual(self.route("GET", chat)[1], {"grant": None})
        self.assertEqual(self.route("DELETE", chat)[1], {"revoked": False})

    def test_the_grant_route_refuses_an_ungranted_workspace_and_a_bad_mode(self):
        chat = self.conversation("1" * 32)
        with self.assertRaisesRegex(InputError, "Choose a granted workspace"):
            self.route("POST", chat, {"workspaceId": "nope", "mode": "write"})
        with self.assertRaisesRegex(InputError, "Choose read or write"):
            self.route("POST", chat, {"workspaceId": "ws", "mode": "rw"})

    def test_the_grant_route_refuses_a_foreign_conversation(self):
        with self.assertRaisesRegex(InputError, "Unknown conversation for this Mycelium"):
            self.route("POST", self.foreign_chat("2" * 32), {"workspaceId": "ws", "mode": "read"})


class StartRouteTest(RuntimeConversations):
    """The headless start route forwards the profile and recall selection."""

    def handler(self, payload, seen):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(
            library=self.store.library, conversations=self.store,
            workspaces=SimpleNamespace(root=lambda key: {"ws": Path(self.workspace_path)}[key]),
            agents=SimpleNamespace(start=lambda *args, **options: seen.append(options) or {"sessionId": "s"}))
        handler.json = Mock()
        handler.command = "POST"
        handler.body = lambda required, optional=(): payload
        handler.native_configuration = lambda mycelium_id, data: ("codex", {"identity": None})
        return handler

    def route(self, handler):
        path = f"/api/mycelia/{self.scope}/native/start"
        handler.native(NATIVE_ROUTE.fullmatch(path), SimpleNamespace(path=path, query=""))

    def test_a_card_chat_forwards_no_profile_and_no_recall(self):
        seen = []
        self.route(self.handler({"workspaceId": None, "question": "hello"}, seen))
        self.assertEqual((seen[0]["profile"], seen[0]["recall_ids"]), (None, None))

    def test_the_start_route_forwards_a_conversation_selection(self):
        seen = []
        self.route(self.handler({"workspaceId": None, "question": "hello",
                                 "profile": CONVERSATION_PROFILE, "recallIds": [ENTRY["id"]]}, seen))
        self.assertEqual((seen[0]["profile"], seen[0]["recall_ids"]), (CONVERSATION_PROFILE, [ENTRY["id"]]))

    def test_the_start_route_refuses_a_widening_profile_or_bad_recall_ids(self):
        for payload, message in (
            ({"workspaceId": None, "question": "hi", "profile": "ide"}, "only be narrowed"),
            ({"workspaceId": None, "question": "hi", "profile": "workspace"}, "only be narrowed"),
            ({"workspaceId": None, "question": "hi", "recallIds": "a" * 32}, "at most 16 memory IDs"),
            ({"workspaceId": None, "question": "hi", "recallIds": ["A" * 32]}, "at most 16 memory IDs"),
            ({"workspaceId": None, "question": "hi", "recallIds": ["a" * 32] * 17}, "at most 16 memory IDs"),
        ):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(InputError, message):
                    self.route(self.handler(payload, []))


class AcpConversationRefusalTest(unittest.TestCase):
    """An ACP agent owns its session and has no grant path yet, so only an
    explicit conversation is refused; card chat still starts."""

    def registry(self):
        registry = AgentRuntimes.__new__(AgentRuntimes)
        self.started = []
        transport = SimpleNamespace(
            supports_conversation=False,
            start=lambda *args, **options: self.started.append(options) or {"sessionId": "s"})
        registry.lock = threading.RLock()
        registry.items, registry.card_items = {"codex": object()}, {}
        registry.catalog = {"codex": {"available": True}}
        registry._refresh = lambda: None
        registry._workspace_agent = lambda *args, **options: None
        registry._transport = lambda agent, workspace, path: transport
        return registry

    def test_only_an_explicit_conversation_is_refused(self):
        registry = self.registry()
        registry.start("codex", "a" * 32, None, None, None, "hello", [])
        self.assertEqual(len(self.started), 1)
        with self.assertRaisesRegex(ValueError, "cannot run a conversation yet"):
            registry.start("codex", "a" * 32, None, None, None, "hello", [],
                           profile=CONVERSATION_PROFILE)
        self.assertEqual(len(self.started), 1)


if __name__ == "__main__":
    unittest.main()

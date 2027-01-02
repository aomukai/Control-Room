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
import shutil
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import acp_runtime
import agent_sandbox
from acp_runtime import ACPRuntime, AgentRuntimes, OmpWorkbenchRuntime
from conversations import grant_expiry, migrate_conversations, now
from host import NATIVE_ROUTE, Handler
from memories import InputError
from native_runtime import CONTINUATION_QUESTION, CONVERSATION_PROFILE, _Session
from tests.test_pending_decisions import Library, RuntimeBase
from yolo import write_settings

ENTRY = {"id": "e" * 32, "text": "Assistant: the granted workspace is personal/."}


class RecallLibrary(Library):
    """The store's library surface, plus the entries a conversation may recall.

    ``inspect`` records every lookup and refuses an id this scope does not hold,
    so a test can prove the runtime resolved exactly the selection it was given
    and skipped the rest."""

    def __init__(self, scope, root, entries=None):
        super().__init__(scope, root)
        self.entries = dict(entries or {})
        self.looked_up = []

    def memories(self, scope, query, limit=4, attribution=None):
        self.require_personal(scope)
        return []

    def inspect(self, scope, entry_id, attribution=None):
        self.require_personal(scope)
        self.looked_up.append(entry_id)
        return self.entries[entry_id]


class RuntimeConversations(RuntimeBase):
    """A live native runtime on a recall-aware store, with a second workspace to
    prove a grant is compared, never just accepted."""

    def setUp(self):
        super().setUp()
        self.store.library = RecallLibrary(self.scope, self.tmp.name)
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
        turn.resume = {"runtime_id": "codex", "provider": "configured",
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
        runtime._recall_enabled = lambda *args: True
        return runtime


class ProfileResolutionTest(RuntimeConversations):
    """The host resolves the profile; the agent never widens it."""

    def test_native_card_requires_host_opt_in_and_sandbox_off(self):
        for enabled, sandbox, card in [("1", False, True), ("0", False, True),
                                       ("1", True, True), ("1", False, False)]:
            write_settings(self.tmp.name, sandbox=sandbox)
            with patch.dict("os.environ", CONTROL_ROOM_NATIVE_CODEX_CHAT=enabled), \
                    patch("native_runtime._workshop", return_value=Path(self.other_path)):
                report = self.runtime.start(self.scope, "", "", None, "hello", [],
                                            profile=CONVERSATION_PROFILE, _card_chat=card)
            session = self.runtime._sessions[report["sessionId"]]
            expected = enabled == "1" and not sandbox and card
            self.assertEqual(session.native, expected)
            self.assertEqual(session.card_cwd, self.other_path if expected else "")
            self.assertFalse(session.path)
            session.status = "completed"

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

    def test_yolo_reaches_a_conversation_start_on_the_operator_setting_alone(self):
        write_settings(self.tmp.name, yolo=True)
        report = self.runtime.start(self.scope, None, None, None, "hello", [],
                                    profile=CONVERSATION_PROFILE)
        session = self.runtime._sessions[report["sessionId"]]
        self.assertEqual(session.profile, CONVERSATION_PROFILE)
        self.assertTrue(session.auto_approve)
        self.assertTrue(self.runtime._auto_approve(session))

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
        handler.native_configuration = lambda mycelium_id, data, preset=None: ("codex", {"identity": None})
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
            # A well-formed selection outside a conversation is refused at the
            # host boundary, exactly as the runtime would refuse it later.
            ({"workspaceId": None, "question": "hi", "recallIds": [ENTRY["id"]]}, "only valid for a conversation"),
        ):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(InputError, message):
                    self.route(self.handler(payload, []))


class ExecutionGrantLifetimeTest(RuntimeConversations):
    """The grant is a bounded lease, never an immortal capability."""

    def test_a_grant_carries_a_bounded_expiry(self):
        chat = self.conversation("1" * 32)
        grant = self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "read")
        self.assertIn("expiresAt", grant)
        self.assertGreater(grant["expiresAt"], grant["createdAt"])
        self.assertEqual(self.store.grant(self.scope, chat)["expiresAt"], grant["expiresAt"])

    def expire(self, chat, instant="2000-01-01T00:00:00+00:00"):
        with self.store.db(self.scope) as db:
            db.execute("UPDATE execution_grants SET expires=? WHERE scope=? AND conversation=?",
                       (instant, self.scope, chat))

    def legacy_row(self, chat, created):
        """The pre-expiry layout, exactly as an upgrade finds it."""
        with self.store.db(self.scope) as db:
            db.execute("DROP TABLE execution_grants")
            db.execute("CREATE TABLE execution_grants(scope TEXT NOT NULL, conversation TEXT NOT NULL, "
                       "workspace TEXT NOT NULL, path TEXT NOT NULL, mode TEXT NOT NULL, created TEXT NOT NULL, "
                       "PRIMARY KEY (scope, conversation))")
            db.execute("INSERT INTO execution_grants VALUES (?,?,?,?,?,?)",
                       (self.scope, chat, "ws", self.workspace_path, "read", created))
            migrate_conversations(db)
            return db.execute("SELECT created, expires FROM execution_grants WHERE conversation=?",
                              (chat,)).fetchone()

    def test_an_expired_grant_is_absent_and_refuses_the_turn(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        self.expire(chat)
        self.assertIsNone(self.store.grant(self.scope, chat))
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            self.runtime.start(self.scope, "ws", self.workspace_path, chat, "hello", [],
                               profile=CONVERSATION_PROFILE)

    def test_a_legacy_row_is_bounded_from_its_own_creation(self):
        chat = self.conversation("1" * 32)
        row = self.legacy_row(chat, now())
        self.assertEqual(row["expires"], grant_expiry(row["created"]))
        self.assertIsNotNone(self.store.grant(self.scope, chat))

    def test_an_ancient_legacy_row_expires_instead_of_being_kept_forever(self):
        chat = self.conversation("1" * 32)
        self.legacy_row(chat, "2000-01-01T00:00:00+00:00")
        self.assertIsNone(self.store.grant(self.scope, chat))


class GrantRevalidationTest(RuntimeConversations):
    """The durable grant is re-read at every turn start, rollover and answer."""

    def test_revocation_is_immediate_at_the_next_turn(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        self.runtime.start(self.scope, "ws", self.workspace_path, chat, "hello", [],
                           profile=CONVERSATION_PROFILE)
        self.assertTrue(self.store.clear_grant(self.scope, chat))
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            self.runtime.start(self.scope, "ws", self.workspace_path, chat, "again", [],
                               profile=CONVERSATION_PROFILE)

    def saved(self, chat, turn_id):
        """A live host-owned checkpoint that did not stop for the user."""
        turn = _Session(turn_id, self.scope, "ws", self.workspace_path, chat, None)
        turn.status, turn.rollover_enabled, turn.rollover_saved = "completed", True, True
        turn.resume = {"runtime_id": "codex", "provider": "configured",
                       "profile": CONVERSATION_PROFILE}
        self.runtime._sessions[turn.id] = turn
        self.store.seed(chat, turn.id, state="running")
        self.accept(turn)
        self.finish(turn, arm=False)
        return turn

    def resume(self, session):
        """The host's own continuation start, exactly as the scheduler replays it.

        The registry consumes ``runtime_id`` and re-resolves the transport, so
        only the runtime's own start options reach the entry point."""
        options = {key: value for key, value in session.resume.items() if key != "runtime_id"}
        return self.runtime.start(self.scope, session.workspace, session.path, session.conversation,
                                  CONTINUATION_QUESTION, [], resume_from=session.id, rollover=True,
                                  own_continuation=True, **options)

    def test_read_checkpoint_cannot_acquire_a_new_write_grant(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "read")
        saved = self.saved(chat, "b" * 32)
        saved.grant = {"mode": "read"}
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        with self.assertRaisesRegex(ValueError, "authorize workspace writes"):
            self.resume(saved)

    def test_a_revoked_grant_is_not_resurrected_by_a_rollover_resume(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        saved = self.saved(chat, "b" * 32)
        self.store.clear_grant(self.scope, chat)
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            self.resume(saved)

    def test_a_revoked_grant_stops_answering_a_live_pause(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        paused = self.paused(chat, "b" * 32)
        decision = self.store.decision(self.scope, paused.id)
        self.store.clear_grant(self.scope, chat)
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            self.runtime.answer_decision(self.scope, paused.id, decision["id"], "Change host.py.")
        self.assertEqual(self.store.decision(self.scope, paused.id)["state"], "pending")

    def test_a_dead_grant_in_a_snapshot_is_not_restored_by_an_answer(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        paused = self.paused(chat, "b" * 32)
        decision = self.store.decision(self.scope, paused.id)
        self.store.clear_grant(self.scope, chat)
        runtime = self.restarted()
        recovered = runtime._recovered_predecessor(self.scope, chat, decision["id"])
        # The snapshot still rebuilds the pause, but it is evidence, not authority.
        self.assertIsNotNone(recovered)
        with self.assertRaisesRegex(ValueError, "no execution grant"):
            runtime.answer_decision(self.scope, paused.id, decision["id"], "Change host.py.")
        self.assertEqual(self.store.decision(self.scope, paused.id)["state"], "pending")
        turns = {turn["id"] for turn in self.store.read(self.scope, chat)["turns"]}
        self.assertEqual(turns, {paused.id})


class ConversationWorkspaceCapabilityTest(RuntimeConversations):
    """A transport that cannot bind a workspace refuses a conversation that
    selects a grant, and still hosts a scopeless one."""

    def test_a_granted_conversation_is_refused_where_no_workspace_can_be_bound(self):
        chat = self.conversation("1" * 32)
        self.store.set_grant(self.scope, chat, "ws", self.workspace_path, "write")
        self.runtime.conversation_workspace = False
        with self.assertRaisesRegex(ValueError, "cannot open a granted workspace"):
            self.runtime.start(self.scope, "ws", self.workspace_path, chat, "hello", [],
                               profile=CONVERSATION_PROFILE)
        report = self.runtime.start(self.scope, None, None, chat, "hello", [], profile=CONVERSATION_PROFILE)
        session = self.runtime._sessions[report["sessionId"]]
        self.assertEqual((session.workspace, session.path, session.grant), ("", "", None))

    def test_the_workbench_cannot_bind_a_workspace_and_the_acp_runtime_can(self):
        self.assertFalse(OmpWorkbenchRuntime.conversation_workspace)
        self.assertTrue(ACPRuntime.conversation_workspace)


class _Capture:
    """A connection that records its launch argv instead of spawning a child."""

    def __init__(self, argv, env, *, native=None, stderr_path=None):
        self.argv, self.env = argv, env


class AcpConversationBoundaryTest(unittest.TestCase):
    """The ACP conversation is enforced at the sandbox boundary: the grant mode
    decides the workspace bind, and the host, never prompt text, decides the
    profile and the approval routing."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = TemporaryDirectory()
        self.addCleanup(self.ws.cleanup)
        self.path = str(Path(self.ws.name).resolve())

    def runtime(self, **config):
        runtime = ACPRuntime.__new__(ACPRuntime)
        runtime._data_root = Path(self.tmp.name).resolve()
        runtime.config = {"id": "acp-test", "name": "Test", "command": "/bin/true", "args": [],
                          "settings": [], "mounts": [], "env": {}, **config}
        return runtime

    def session(self, profile, *, mode=None, workspace="ws", path=None):
        return _Session("a" * 32, "b" * 32, workspace, path or "", "c" * 32, None, profile=profile,
                        grant={"workspaceId": workspace, "mode": mode} if mode else None)

    def launch(self, runtime, session):
        with patch.object(agent_sandbox, "resolve_mounts", return_value=([], {})), \
                patch.object(acp_runtime, "ACPConnection", _Capture):
            return runtime._launch(session, "/bin/true")

    @staticmethod
    def bind(argv):
        index = argv.index("/workspace")
        return (argv[index - 1], None) if argv[index - 1] == "--tmpfs" else (argv[index - 2], argv[index - 1])

    def test_conversation_support_needs_the_sandbox_boundary(self):
        runtime = self.runtime()
        self.assertIsInstance(ACPRuntime.supports_conversation, property)
        with patch.object(acp_runtime.sys, "platform", "linux"), \
                patch.object(acp_runtime.shutil, "which", return_value="/usr/bin/bwrap"):
            self.assertTrue(runtime.supports_conversation)
        with patch.object(acp_runtime.sys, "platform", "linux"), \
                patch.object(acp_runtime.shutil, "which", return_value=None):
            self.assertFalse(runtime.supports_conversation)
        with patch.object(acp_runtime.sys, "platform", "win32"), \
                patch.object(acp_runtime.shutil, "which", return_value="/usr/bin/bwrap"):
            self.assertFalse(runtime.supports_conversation)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "Bubblewrap required")
    def test_the_grant_mode_decides_the_workspace_bind(self):
        runtime = self.runtime()
        cases = (
            ("read grant", self.session(CONVERSATION_PROFILE, mode="read", path=self.path),
             ("--ro-bind", self.path)),
            ("write grant", self.session(CONVERSATION_PROFILE, mode="write", path=self.path),
             ("--bind", self.path)),
            ("ide turn", self.session("ide", path=self.path), ("--bind", self.path)),
            ("scopeless conversation", self.session(CONVERSATION_PROFILE, workspace=""), ("--tmpfs", None)),
        )
        for label, session, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(self.bind(self.launch(runtime, session).argv), expected)

    def test_yolo_applies_uniformly_to_every_profile(self):
        runtime = self.runtime(family="oh-my-pi")
        conversation = self.session(CONVERSATION_PROFILE, mode="read", path=self.path)
        ide = self.session("ide", path=self.path)
        with patch.object(acp_runtime, "approval_granted", return_value=True):
            self.assertTrue(runtime._may_auto_approve(conversation))
            self.assertTrue(runtime._may_auto_approve(ide))
            self.assertEqual(runtime._approval_args(conversation), [])
            self.assertEqual(runtime._approval_args(ide), [])
        with patch.object(acp_runtime, "approval_granted", return_value=False):
            self.assertEqual(runtime._approval_args(conversation), [])
            self.assertEqual(runtime._approval_args(ide), [])


class AcpConversationRefusalTest(unittest.TestCase):
    """A transport that does not support conversations refuses only an explicit
    conversation; card chat still starts."""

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


class TaskContextTest(RuntimeConversations):
    def bind(self, chat):
        with self.runtime._conversation_db() as db:
            db.execute("UPDATE conversations SET thread_id='existing' WHERE id=?", (chat,))

    def test_failed_prior_continuation_cannot_resume(self):
        self.bind(self.chat)
        self.store.seed(self.chat, 'd' * 32)
        with self.store.db(self.scope) as db:
            db.execute("UPDATE turns SET continuation='failed' WHERE chat=?", (self.chat,))
        result = self.runtime.start(self.scope, 'ws', self.workspace_path, self.chat, 'recover', [])
        self.assertIsNone(self.runtime._sessions[result['sessionId']].thread_id)

    def test_direct_chat_does_not_inherit_a_thread(self):
        chat = self.conversation('d' * 32)
        self.bind(chat)
        result = self.runtime.start(self.scope, None, None, chat, 'hello', [], profile='conversation')
        self.assertIsNone(self.runtime._sessions[result['sessionId']].thread_id)

    def test_retire_only_exhausted_thread_before_checkpoint_capture(self):
        self.bind(self.chat)
        other = self.conversation('d' * 32)
        self.bind(other)
        turn = self.session('a' * 32, thread_id='existing', started_turn=True,
                            status='running')
        turn.turn_id = 'native'
        for tokens, expected in [(50000, 'existing'), (210664, None)]:
            self.runtime._dispatch(turn, None, dict(method='thread/tokenUsage/updated', params=dict(
                threadId='existing', turnId='native',
                tokenUsage=dict(last=dict(totalTokens=tokens), modelContextWindow=258400))))
            self.assertEqual(self.row(self.chat)[3], expected)
            self.assertEqual(self.row(other)[3], 'existing')
        self.assertTrue(turn.forced_rollover)
        self.assertEqual(turn.thread_id, 'existing')

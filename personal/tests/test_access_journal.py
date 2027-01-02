"""Run with PYTHONPATH=personal python3 -m unittest discover -s personal/tests.

Contract tests for the private rolling Mycelium cell access journal stored as
JSON Lines in ``access.jsonl``: recording, querying, the rolling 72-hour window,
periodic pruning, and privacy in the data root. Integration tests wire real
recall/lookup attribution through a real Library and the recall tools.

Each observed cell is recorded as its own JSON line with a scalar ``cell_id``,
a distinct opaque ``access_id``, UTC ``timestamp``, ``store_id``,
``core_card_revision``, ``workspace``, ``task_or_session_id``, ``turn_id`` and
``access_origin``. No grouped cells, null/placeholder attribution, names,
bodies, prompts, paths or secrets appear in the journal.
"""

from contextlib import closing
from datetime import datetime, timezone, timedelta
import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from access_journal import AccessJournal, ACCESS_WINDOW_HOURS
from recall_tools import RecallTools

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Mycelium"))

EXPECTED_KEYS = {
    "access_id", "timestamp", "store_id", "cell_id", "access_origin",
    "turn_id", "workspace", "task_or_session_id", "core_card_revision",
}

FULL_ATTRIBUTION = {
    "turn_id": "turn-1",
    "workspace": "ws-1",
    "task_or_session_id": "task-1",
    "core_card_revision": "rev-1",
}


def read_raw_journal(root):
    path = Path(root) / "access.jsonl"
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def assert_utc(test, timestamp):
    parsed = datetime.fromisoformat(timestamp)
    test.assertIsNotNone(parsed.tzinfo)
    test.assertEqual(parsed.utcoffset(), timedelta(0))


def assert_attribution(test, event, attribution):
    for key, value in attribution.items():
        test.assertEqual(event[key], value)
    test.assertEqual(set(event), EXPECTED_KEYS)
    assert_utc(test, event["timestamp"])


class AccessJournalContractTest(unittest.TestCase):
    """Contract tests for the JSONL access journal format."""

    def test_record_and_query_access_events(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            access_id = journal.record(
                "mind-a", "cell-1", "recall", **FULL_ATTRIBUTION)
            self.assertTrue(access_id)
            events = journal.events(store="mind-a")
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event["access_id"], access_id)
            self.assertEqual(event["store_id"], "mind-a")
            self.assertEqual(event["cell_id"], "cell-1")
            self.assertEqual(event["access_origin"], "recall")
            assert_attribution(self, event, FULL_ATTRIBUTION)
            lines = read_raw_journal(directory)
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["access_id"], access_id)
            self.assertEqual(lines[0]["cell_id"], "cell-1")
            self.assertEqual(set(lines[0]), EXPECTED_KEYS)

    def test_each_cell_gets_its_own_line_with_distinct_access_id(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            journal.record("mind-a", "cell-1", "recall", turn_id="turn-1")
            journal.record("mind-a", "cell-2", "inspect", turn_id="turn-2")
            events = journal.events(store="mind-a")
            self.assertEqual(len(events), 2)
            access_ids = [event["access_id"] for event in events]
            self.assertEqual(len(set(access_ids)), 2, "Each line must have a distinct access_id")
            cell_ids = [event["cell_id"] for event in events]
            self.assertEqual(cell_ids, ["cell-1", "cell-2"])
            lines = read_raw_journal(directory)
            self.assertEqual(len(lines), 2, "Two cells must yield two lines")
            self.assertEqual(lines[0]["cell_id"], "cell-1")
            self.assertEqual(lines[1]["cell_id"], "cell-2")
            self.assertEqual(lines[0]["turn_id"], "turn-1")
            self.assertEqual(lines[1]["turn_id"], "turn-2")

    def test_query_filters_by_store_origin_turn_workspace_task(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            journal.record("mind-a", "cell-1", "recall", **FULL_ATTRIBUTION)
            journal.record("mind-b", "cell-2", "inspect", turn_id="turn-2",
                           workspace="ws-2", task_or_session_id="task-2",
                           core_card_revision="rev-2")
            self.assertEqual(len(journal.events(store="mind-a")), 1)
            self.assertEqual(len(journal.events(store="mind-b")), 1)
            self.assertEqual(len(journal.events(access_origin="recall")), 1)
            self.assertEqual(len(journal.events(access_origin="inspect")), 1)
            self.assertEqual(len(journal.events(turn_id="turn-1")), 1)
            self.assertEqual(len(journal.events(turn_id="turn-2")), 1)
            self.assertEqual(len(journal.events(workspace="ws-1")), 1)
            self.assertEqual(len(journal.events(workspace="ws-2")), 1)
            self.assertEqual(len(journal.events(workspace="ws-other")), 0)
            self.assertEqual(len(journal.events(task_or_session_id="task-1")), 1)
            self.assertEqual(len(journal.events(task_or_session_id="task-2")), 1)
            self.assertEqual(len(journal.events(task_or_session_id="task-other")), 0)
            self.assertEqual(len(journal.events(cell_id="cell-2")), 1)
            self.assertEqual(len(journal.events(core_card_revision="rev-2")), 1)
            self.assertEqual(len(journal.events(core_card_revision="rev-other")), 0)

    def test_rolling_window_prunes_expired_entries_on_startup(self):
        with TemporaryDirectory() as directory:
            old = datetime.now(timezone.utc) - timedelta(hours=ACCESS_WINDOW_HOURS + 1)
            recent = datetime.now(timezone.utc)
            path = Path(directory) / "access.jsonl"
            with path.open("w", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "access_id": "old-id", "timestamp": old.isoformat(), "store_id": "mind-a",
                    "cell_id": "old-cell", "access_origin": "recall", "turn_id": None,
                    "workspace": None, "task_or_session_id": None, "core_card_revision": None,
                }) + "\n")
                stream.write(json.dumps({
                    "access_id": "new-id", "timestamp": recent.isoformat(), "store_id": "mind-a",
                    "cell_id": "new-cell", "access_origin": "recall", "turn_id": None,
                    "workspace": None, "task_or_session_id": None, "core_card_revision": None,
                }) + "\n")
            journal = AccessJournal(directory)
            events = journal.events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["access_id"], "new-id")
            self.assertEqual(events[0]["cell_id"], "new-cell")

    def test_periodic_pruning_removes_expired_entries(self):
        with TemporaryDirectory() as directory:
            clock = lambda: datetime.now(timezone.utc)
            journal = AccessJournal(directory, clock=clock)
            old = datetime.now(timezone.utc) - timedelta(hours=ACCESS_WINDOW_HOURS + 1)
            with (Path(directory) / "access.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "access_id": "old-id", "timestamp": old.isoformat(), "store_id": "mind-a",
                    "cell_id": "old-cell", "access_origin": "recall", "turn_id": None,
                    "workspace": None, "task_or_session_id": None, "core_card_revision": None,
                }) + "\n")
            journal.prune()
            self.assertEqual(len(journal.events()), 0)

    def test_access_journal_is_private_in_data_root(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            path = Path(directory) / "access.jsonl"
            journal.record("mind-a", "cell-1", "recall")
            self.assertTrue(path.is_file())
            # Private file permissions in the data root, outside version control.
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            lines = read_raw_journal(directory)
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["store_id"], "mind-a")
            self.assertEqual(lines[0]["cell_id"], "cell-1")
            self.assertEqual(set(lines[0]), EXPECTED_KEYS)

    def test_no_null_or_placeholder_attribution(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            journal.record("mind-a", "cell-1", "recall", **FULL_ATTRIBUTION)
            events = journal.events()
            self.assertEqual(len(events), 1)
            event = events[0]
            # With attribution supplied, every attribution field carries the
            # exact supplied value: never null, empty or a placeholder.
            for key, value in FULL_ATTRIBUTION.items():
                self.assertEqual(event[key], value)
            self.assertEqual(event["store_id"], "mind-a")
            self.assertEqual(event["cell_id"], "cell-1")
            self.assertEqual(event["access_origin"], "recall")
            for key in ("store_id", "cell_id", "access_origin", *FULL_ATTRIBUTION):
                self.assertNotIn(event[key], ("", "null", "None", "placeholder", "unknown", None),
                                 f"Field {key} should not be null or placeholder: {event[key]!r}")

    def test_record_rejects_grouped_cell_id(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            with self.assertRaises(TypeError):
                journal.record("mind-a", ["cell-1", "cell-2"], "recall")
            with self.assertRaises(TypeError):
                journal.record("mind-a", "cell-1", "recall", turn_id=["turn-1"])

    def test_concurrent_writers_do_not_lose_records(self):
        """Four journal instances writing in parallel keep every record.

        Each writer owns its own AccessJournal (hence its own lock-file
        descriptor), so only the advisory flock in ``_locked`` serialises
        their read-modify-write cycles; a barrier maximises contention.
        """
        with TemporaryDirectory() as directory:
            writers, per_writer = 4, 25
            barrier = threading.Barrier(writers)

            def write_batch(writer):
                journal = AccessJournal(directory)
                barrier.wait()
                for index in range(per_writer):
                    journal.record("mind-a", f"cell-{writer}-{index}", "recall")

            threads = [threading.Thread(target=write_batch, args=(writer,))
                       for writer in range(writers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            events = AccessJournal(directory).events(store="mind-a")
            self.assertEqual(len(events), writers * per_writer)
            self.assertEqual(len({event["access_id"] for event in events}),
                             writers * per_writer)
            self.assertEqual(
                {event["cell_id"] for event in events},
                {f"cell-{w}-{i}" for w in range(writers) for i in range(per_writer)})

    def test_existing_data_root_is_tightened_to_0700(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "journal"
            root.mkdir(mode=0o755)
            os.chmod(root, 0o755)  # mkdir umask may already tighten; force loose.
            self.assertEqual(root.stat().st_mode & 0o777, 0o755)
            AccessJournal(root)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)

    def _append_event(self, root, access_id, timestamp):
        with (Path(root) / "access.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "access_id": access_id, "timestamp": timestamp.isoformat(),
                "store_id": "mind-a", "cell_id": access_id, "access_origin": "recall",
                "turn_id": None, "workspace": None, "task_or_session_id": None,
                "core_card_revision": None}) + "\n")

    def test_periodic_prune_runs_from_events_after_interval(self):
        """``events()`` prunes on its own once the interval elapsed.

        Startup prunes at construction; this drives the periodic path through
        ``events()`` alone — no direct ``prune()`` call — past
        ``PRUNE_INTERVAL_HOURS`` (24h), keeping a 25-hour-old entry and
        dropping one already older than 72h.
        """
        with TemporaryDirectory() as directory:
            now = {"value": datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)}
            journal = AccessJournal(directory, clock=lambda: now["value"])
            journal.record("mind-a", "recent-cell", "recall")
            self._append_event(directory, "old-id", now["value"] - timedelta(hours=73))
            # Within the interval the throttled prune has not run yet.
            self.assertEqual(len(journal.events()), 2)
            now["value"] += timedelta(hours=25)
            events = journal.events()
            self.assertEqual([event["cell_id"] for event in events], ["recent-cell"])

    def test_periodic_prune_runs_from_record_after_interval(self):
        with TemporaryDirectory() as directory:
            now = {"value": datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)}
            journal = AccessJournal(directory, clock=lambda: now["value"])
            journal.record("mind-a", "recent-cell", "recall")
            self._append_event(directory, "old-id", now["value"] - timedelta(hours=73))
            now["value"] += timedelta(hours=25)
            journal.record("mind-a", "new-cell", "recall")
            self.assertEqual(
                sorted(event["cell_id"] for event in journal.events()),
                ["new-cell", "recent-cell"])


class AccessJournalIntegrationTest(unittest.TestCase):
    """Integration tests wiring real recall/lookup attribution through a Library."""

    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to a Mycelium checkout.")
        from memories import Library
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data_root = Path(self._tmp.name) / "data"
        self.lib = Library(self.data_root, SOURCE)
        self.scope = self.lib.start_personal_ai("Alpha")["id"]
        self.entry = self.lib.capture(self.scope, "A remembered experience for recall attribution",
                                      operation_id="op-recall")

    def raw_events(self):
        return read_raw_journal(self.data_root)

    @staticmethod
    def access_only(events):
        """Only access events; lookup/outbound share access.jsonl now."""
        return [event for event in events if event.get("kind", "access") == "access"]

    def test_recall_records_access_with_store_attribution(self):
        attribution = {
            "turn_id": "turn-recall-1",
            "workspace": "ws-recall",
            "task_or_session_id": "session-recall-1",
            "core_card_revision": "card-recall@unsealed",
        }
        before = len(self.raw_events())
        entries = self.lib.memories(self.scope, "", attribution=attribution)
        self.assertTrue(entries)
        delta = self.access_only(self.raw_events()[before:])
        self.assertEqual(len(delta), len(entries))
        self.assertEqual({event["cell_id"] for event in delta},
                         {entry["id"] for entry in entries})
        self.assertEqual(len({event["access_id"] for event in delta}), len(delta))
        for event in delta:
            self.assertEqual(event["store_id"], self.scope)
            self.assertEqual(event["access_origin"], "recall")
            assert_attribution(self, event, attribution)
        journal_text = (self.data_root / "access.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("A remembered experience for recall attribution", journal_text)

    def test_inspect_records_access_with_store_attribution(self):
        attribution = {
            "turn_id": "turn-inspect-1",
            "workspace": "ws-inspect",
            "task_or_session_id": "session-inspect-1",
            "core_card_revision": "card-inspect@unsealed",
        }
        before = len(self.raw_events())
        item = self.lib.inspect(self.scope, self.entry["id"], attribution=attribution)
        self.assertEqual(item["id"], self.entry["id"])
        delta = self.access_only(self.raw_events()[before:])
        # One line per cell row inspect returned, no duplicate for the entry id.
        self.assertEqual([event["cell_id"] for event in delta],
                         [cell["id"] for cell in item.get("cells", [])])
        self.assertTrue(delta)
        for event in delta:
            self.assertEqual(event["store_id"], self.scope)
            self.assertEqual(event["access_origin"], "inspect")
            assert_attribution(self, event, attribution)

    def test_recall_tool_lookup_attribution(self):
        attribution = {
            "turn_id": "turn-tool-1",
            "workspace": "ws-tool",
            "task_or_session_id": "session-tool-1",
            "core_card_revision": "card-tool@unsealed",
        }
        calls = []
        tools = RecallTools(self.lib, self.scope, lambda ids, name: calls.append((ids, name)),
                            attribution=attribution)
        before = len(self.raw_events())
        result = tools.call("recall", {"query": ""})
        self.assertIn("memories", result)
        delta = self.access_only(self.raw_events()[before:])
        self.assertGreaterEqual(len(delta), 1)
        for event in delta:
            self.assertEqual(event["store_id"], self.scope)
            self.assertEqual(event["access_origin"], "recall")
            assert_attribution(self, event, attribution)
        self.assertEqual(calls[0][1], "recall")
        before = len(self.raw_events())
        result = tools.call("inspect_memory", {"id": self.entry["id"]})
        self.assertIn("memory", result)
        delta = self.access_only(self.raw_events()[before:])
        self.assertGreaterEqual(len(delta), 1)
        for event in delta:
            self.assertEqual(event["store_id"], self.scope)
            self.assertEqual(event["access_origin"], "inspect")
            assert_attribution(self, event, attribution)
        self.assertEqual(calls[-1][1], "inspect_memory")

    def test_two_cards_sharing_one_provider_yield_distinguishable_revisions(self):
        from core_presets import CorePresets
        from memories import Library
        from openai_provider import OpenAICompatible
        with TemporaryDirectory() as directory:
            root = Path(directory)
            lib = Library(root / "data", SOURCE)
            scope = lib.start_personal_ai("Cards")["id"]
            lib.capture(scope, "Alpha memory for revision attribution", operation_id="op-a")
            lib.capture(scope, "Beta memory for revision attribution", operation_id="op-b")
            store = OpenAICompatible(root)
            provider = store.configure(
                {"name": "Local", "baseUrl": "http://127.0.0.1:18090/v1",
                 "apiKey": "sk-local", "models": ["qwen4-35b", "lfm3-1.7b"]})["id"]
            presets = CorePresets(root, None, None, store)
            alpha = presets.create(
                {"name": "Alpha Card", "endpoint": provider, "model": "qwen4-35b"})
            beta = presets.create(
                {"name": "Beta Card", "endpoint": provider, "model": "lfm3-1.7b"})
            self.assertEqual(alpha["endpoint"], beta["endpoint"])
            self.assertNotEqual(alpha["id"], beta["id"])
            alpha = presets.seal(alpha["id"])
            self.assertTrue(alpha["sealedAt"])
            self.assertIsNone(beta["sealedAt"])
            entry_ids = {entry["id"] for entry in lib.memories(scope, "")}
            self.assertEqual(len(entry_ids), 2)
            revision_a = f"{alpha['id']}@{alpha['sealedAt']}"
            revision_b = f"{beta['id']}@unsealed"
            # Attribution calls: each card logs the same cells under its own
            # revision and turn, so sharing a provider cannot blur them.
            entries_a = lib.memories(scope, "", attribution={
                "turn_id": "turn-card-a", "task_or_session_id": "session-card-a",
                "core_card_revision": revision_a})
            entries_b = lib.memories(scope, "", attribution={
                "turn_id": "turn-card-b", "task_or_session_id": "session-card-b",
                "core_card_revision": revision_b})
            self.assertEqual({entry["id"] for entry in entries_a}, entry_ids)
            self.assertEqual({entry["id"] for entry in entries_b}, entry_ids)
            journal = lib.access_journal()
            events_a = journal.events(store=scope, core_card_revision=revision_a, kind="access")
            events_b = journal.events(store=scope, core_card_revision=revision_b, kind="access")
            self.assertEqual(len(events_a), len(entries_a))
            self.assertEqual(len(events_b), len(entries_b))
            for event in events_a:
                self.assertEqual(event["store_id"], scope)
                self.assertEqual(event["turn_id"], "turn-card-a")
                self.assertEqual(event["task_or_session_id"], "session-card-a")
            for event in events_b:
                self.assertEqual(event["store_id"], scope)
                self.assertEqual(event["turn_id"], "turn-card-b")
                self.assertEqual(event["task_or_session_id"], "session-card-b")

    def test_only_adopted_legacy_store_accessible_and_logged(self):
        from memories import CATALOG_ID, Library
        with TemporaryDirectory() as directory:
            data = Path(directory) / "legacy"
            data.mkdir(mode=0o700)
            scopes = ["1" * 32, "2" * 32]
            helper = Library(Path(directory) / "helper", SOURCE)
            with closing(sqlite3.connect(data / "control-room.sqlite3")) as catalog, catalog:
                catalog.execute(f"PRAGMA application_id={CATALOG_ID}")
                catalog.execute(
                    "CREATE TABLE mycelia(id TEXT PRIMARY KEY,name TEXT,normalized_name TEXT UNIQUE)")
                for scope, name in zip(scopes, ("East", "West")):
                    catalog.execute("INSERT INTO mycelia VALUES (?,?,?)", (scope, name, name.lower()))
                    with closing(helper.store_type(data / f"{scope}.sqlite3")) as store:
                        helper.retrieval.setup(store)
                        store.teach(scope, name, scope, None, "fixture")
            reopened = Library(data, SOURCE)
            reopened.start_personal_ai("West", source_id=scopes[1])
            attribution = {
                "turn_id": "turn-adopted",
                "workspace": "ws-adopted",
                "task_or_session_id": "session-adopted",
                "core_card_revision": "card-adopted@unsealed",
            }
            entries = reopened.memories(scopes[1], "", attribution=attribution)
            self.assertEqual([entry["text"] for entry in entries], ["West"])
            with self.assertRaises(KeyError):
                reopened.memories(scopes[0])
            with self.assertRaises(KeyError):
                reopened.capture(scopes[0], "wrong")
            journal = reopened.access_journal()
            self.assertEqual(journal.events(store=scopes[0]), [])
            events = journal.events(store=scopes[1], kind="access")
            self.assertEqual(len(events), len(entries))
            for event in events:
                self.assertEqual(event["store_id"], scopes[1])
                self.assertEqual(event["cell_id"], scopes[1])
                self.assertEqual(event["access_origin"], "recall")
                assert_attribution(self, event, attribution)
            raw = read_raw_journal(data)
            self.assertEqual({line["store_id"] for line in raw}, {scopes[1]})

    def test_session_recall_records_access_with_attribution(self):
        from simple_chat import SimpleChat
        attribution = {
            "turn_id": "turn-session-recall",
            "task_or_session_id": "session-session-recall",
            "core_card_revision": "card-session@unsealed",
        }
        service = SimpleChat(self.data_root, self.lib, None, None)
        rows = service._session_recall(self.scope, [self.entry["id"]], attribution)
        self.assertEqual([row["id"] for row in rows], [self.entry["id"]])
        raw = self.raw_events()
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]["cell_id"], self.entry["id"])
        self.assertEqual(raw[0]["store_id"], self.scope)
        self.assertEqual(raw[0]["access_origin"], "recall")
        assert_attribution(self, raw[0], attribution)

    def test_endpoint_recall_tool_records_query_attribution(self):
        from simple_chat import SimpleChat
        attribution = {
            "turn_id": "turn-endpoint-recall",
            "task_or_session_id": "session-endpoint-recall",
            "core_card_revision": "card-endpoint@unsealed",
        }
        service = SimpleChat(self.data_root, self.lib, None, None)
        output = service._run_tool_call(
            self.scope, "recall_memories", {"query": ""}, attribution=attribution)
        self.assertIn(self.entry["id"], output)
        raw = self.access_only(self.raw_events())
        self.assertTrue(raw)
        for event in raw:
            self.assertEqual(event["store_id"], self.scope)
            self.assertEqual(event["access_origin"], "recall")
            assert_attribution(self, event, attribution)

    def test_native_recall_carries_core_card_revision(self):
        from conversations import Conversations
        from native_runtime import Runtime, _Session
        with TemporaryDirectory() as directory:
            root = Path(directory)
            conversations_root = root / "conversations"
            conversations_root.mkdir()
            conversations = Conversations(self.lib, conversations_root)
            self.addCleanup(conversations.close)
            conversations.record_recall = lambda *args, **kwargs: None
            session = _Session("session-native-1", self.scope, "ws-native",
                               str(root), "chat-native-1", None)
            session.recall_enabled = True
            session.turn_id = "turn-native-1"
            session.resume = {"core_preset": {
                "id": "card-native", "sealedAt": "2027-01-01T00:00:00+00:00"}}
            runtime = Runtime(root, conversations=conversations)
            runtime._start_recall(session)
            self.addCleanup(session.recall_server.close)
            tools = session.recall_server._server.tools
            result = tools.call("recall", {"query": ""})
            self.assertIn("memories", result)
            raw = self.access_only(self.raw_events())
            self.assertTrue(raw)
            for event in raw:
                self.assertEqual(event["store_id"], self.scope)
                self.assertEqual(event["access_origin"], "recall")
                assert_attribution(self, event, {
                    "turn_id": "turn-native-1", "workspace": "ws-native",
                    "task_or_session_id": "session-native-1",
                    "core_card_revision": "card-native@2027-01-01T00:00:00+00:00"})

    def test_bare_recall_and_inspect_record_null_attribution(self):
        """The bare GET routes pass no attribution, so all fields are null.

        ``GET /api/mycelia/<id>/memories`` and ``.../memories/<id>`` (host.py)
        call ``Library.memories``/``inspect`` without an ``attribution``
        argument and carry no turn, workspace, conversation or card in the
        request, so ``_record_access`` defaults every field to None. The
        fields are still present in each journal record.
        """
        self.assertTrue(self.lib.memories(self.scope, ""))
        events = self.access_only(self.raw_events())
        self.assertTrue(events)
        for event in events:
            self.assertEqual(event["access_origin"], "recall")
            for field in FULL_ATTRIBUTION:
                self.assertIsNone(event[field], field)
        before = len(self.raw_events())
        self.lib.inspect(self.scope, self.entry["id"])
        events = self.access_only(self.raw_events()[before:])
        self.assertTrue(events)
        for event in events:
            self.assertEqual(event["access_origin"], "inspect")
            for field in FULL_ATTRIBUTION:
                self.assertIsNone(event[field], field)

    def test_host_automatic_recall_carries_available_attribution_turn_id_null(self):
        """Host automatic recall carries workspace, conversation and card.

        ``turn_id`` is assigned inside ``agents.start``, which the host calls
        only after this recall, so it is genuinely unknown here and must stay
        null rather than fabricated. Every value the request does carry is
        passed through.
        """
        from host import Handler, NATIVE_ROUTE
        from memories import Library
        with TemporaryDirectory() as directory:
            memories = Mock(return_value=[])
            library = SimpleNamespace(
                require_personal=lambda mycelium_id: None,
                card_revision=Library.card_revision, memories=memories)
            handler = Handler.__new__(Handler)
            handler.command = "POST"
            handler.body = lambda *args, **kwargs: {
                "workspaceId": "ws-host", "question": "hello",
                "conversationId": "conv-host"}
            handler.json = Mock()
            handler.server = SimpleNamespace(
                library=library,
                workspaces=SimpleNamespace(root=lambda workspace_id: Path(directory)),
                agents=SimpleNamespace(start=Mock(return_value={"sessionId": "session-1"})))
            handler.native_configuration = (
                lambda scope, data, preset=None: ("codex", {
                    "identity": None,
                    "core_preset": {"id": "card-host", "sealedAt": None}}))
            handler.native(NATIVE_ROUTE.fullmatch(f"/api/mycelia/{'a' * 32}/native/start"), None)
            memories.assert_called_once()
            args, kwargs = memories.call_args
            self.assertEqual(args, ("a" * 32, "hello"))
            self.assertEqual(kwargs["limit"], 4)
            self.assertEqual(kwargs["attribution"], {
                "turn_id": None,
                "workspace": "ws-host",
                "task_or_session_id": "conv-host",
                "core_card_revision": "card-host@unsealed"})
            self.assertEqual(handler.json.call_args.args[0], 201)


class LookupAndOutboundEventTest(unittest.TestCase):
    """Lookup telemetry and outbound stages share access.jsonl and its window."""

    def test_lookup_event_links_access_ids_and_filters_by_kind(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            first = journal.record("mind-a", "cell-1", "recall", turn_id="turn-1")
            second = journal.record("mind-a", "cell-2", "recall", turn_id="turn-1")
            journal.record_lookup(
                "mind-a", "req-1", access_ids=[first, second],
                returned=[{"cell_id": "cell-1", "rank": 0, "method": "lexical", "path": []},
                          {"cell_id": "cell-2", "rank": 1, "method": "association-expansion",
                           "path": [{"source": "cell-1", "type": "association"}]}],
                candidate_count=4, retrieval_version=1,
                attribution={"turn_id": "turn-1"})
            lookups = journal.events(kind="lookup")
            self.assertEqual(len(lookups), 1)
            self.assertEqual(lookups[0]["request_id"], "req-1")
            self.assertEqual(lookups[0]["returned_count"], 2)
            self.assertEqual(lookups[0]["candidate_count"], 4)
            self.assertEqual(lookups[0]["included_count"], None)
            self.assertEqual(len(journal.events(kind="access")), 2)
            linked = journal.events(access_id=first)
            self.assertEqual({event.get("kind", "access") for event in linked},
                             {"access", "lookup"})
            self.assertEqual(journal.events(request_id="req-1"), lookups)
            self.assertEqual(journal.events(kind="outbound"), [])

    def test_outbound_stage_records_blocked_separately_from_sent(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            access_id = journal.record("mind-a", "cell-1", "recall", turn_id="turn-1")
            journal.record_outbound("mind-a", access_id, "out-1", "reader-returned",
                                   "returned", attribution={"turn_id": "turn-1"})
            journal.record_outbound("mind-a", access_id, "out-1", "transport", "blocked",
                                   destination_id="dest-1", grant_revision="grant-1",
                                   policy_decision="deny", attribution={"turn_id": "turn-1"})
            events = journal.events(outbound_request_id="out-1")
            self.assertEqual([event["stage"] for event in events],
                             ["reader-returned", "transport"])
            self.assertEqual(events[1]["outcome"], "blocked")
            self.assertEqual(events[1]["destination_id"], "dest-1")
            self.assertEqual(len(journal.events(access_id=access_id)), 3)
            with self.assertRaises(ValueError):
                journal.record_outbound("mind-a", access_id, "out-1", "sideways", "sent")

    def test_lookup_rejects_query_text_shaped_extra_fields(self):
        with TemporaryDirectory() as directory:
            journal = AccessJournal(directory)
            with self.assertRaises(TypeError):
                journal.record_lookup("mind-a", "req-1", access_ids=[],
                                      returned=[], candidate_count=0,
                                      retrieval_version=1, attribution={"query": "secret"})



class RecallJournalRecovery(unittest.TestCase):
    def test_interrupted_publication_preserves_existing_records(self):
        from unittest.mock import patch
        with TemporaryDirectory() as tmp:
            journal = AccessJournal(tmp)
            journal.record("store", "first", "recall")
            before = journal.path.read_bytes()
            with patch("access_journal.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    journal.record("store", "next", "recall")
            self.assertEqual(journal.path.read_bytes(), before)
            self.assertFalse(list(Path(tmp).glob(".access-*")))

    def test_damage_between_prunes_keeps_valid_events_and_private_original(self):
        with TemporaryDirectory() as tmp:
            journal = AccessJournal(tmp)
            journal.record("store", "first", "recall")
            original = journal.path.read_bytes()
            damaged = original + b'"access_id": "secret"}\n\xff\nnull\n'
            journal.path.write_bytes(damaged)
            with self.assertLogs("access_journal") as logs:
                journal.record("store", "last", "recall")
            self.assertNotIn("secret", str(logs.output))
            backup, = Path(tmp).glob("access.damaged-*")
            self.assertEqual(backup.read_bytes(), damaged)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual([r["cell_id"] for r in AccessJournal(tmp).events()], ["first", "last"])

    @unittest.skipUnless((SOURCE / "mycelium/store.py").is_file(), "requires Mycelium")
    def test_turn_rpc_with_damaged_journal_remains_scoped(self):
        from memories import Library
        from recall_tools import TurnRecallServer
        from urllib.request import ProxyHandler, Request, build_opener
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            library = Library(root / "local", SOURCE)
            scope = library.start_personal_ai("Local")["id"]
            library.capture(scope, "Nightingale", operation_id="op-a")
            other = Library(root / "other", SOURCE)
            foreign = other.start_personal_ai("Other")["id"]
            other.capture(foreign, "Unrelated", operation_id="op-b")
            foreign_ids = {item["id"] for item in other.memories(foreign)}
            path = library.root / "access.jsonl"
            path.write_bytes(b'"access_id": "broken"}\n')
            server = TurnRecallServer(RecallTools(library, scope, lambda ids, via:
                                                  library.validate_recall_ids(scope, ids)))
            try:
                for query in ("", "Nightingale"):
                    payload = dict(jsonrpc="2.0", id=1, method="tools/call",
                                   params=dict(name="recall", arguments=dict(query=query)))
                    request = Request(server.url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
                    with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
                        result = json.load(response)["result"]
                    self.assertFalse(result.get("isError"))
                    rows = json.loads(result["content"][0]["text"])["memories"]
                    if not query:
                        self.assertTrue(rows)
                    self.assertFalse(foreign_ids.intersection(row["id"] for row in rows))
                self.assertTrue(all(row["store_id"] == scope for row in read_raw_journal(library.root)))
            finally:
                server.close()


if __name__ == "__main__":
    unittest.main()

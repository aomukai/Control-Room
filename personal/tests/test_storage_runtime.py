"""Runtime files: the managed inventory and its guarded deletion.

Acceptance 9 — an `ide-tmp` directory and a sealed-checkpoint conversation are
not deletable; deletion of an `inactive` item removes only the validated
subtree; a symlink inside a profile cannot escape the managed root.
"""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import subprocess
import sys
import time
import unittest

from cleanup import delete_runtime_items, live_conversations, runtime_inventory
from conversations import chat_state, runtime_state
from tests.support import symlinks_available

MIND = "a" * 32
CHAT = "b" * 32


class _Library:
    """Just enough of a Library for the durable-state reader."""

    def __init__(self, root, ids):
        self.root = Path(root)
        self._ids = list(ids)

    def registered_ids(self):
        return list(self._ids)


class RuntimeInventoryTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make(self, relative, content=b"data"):
        path = self.root / relative
        if content is None:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return path

    def items(self, **kwargs):
        return {item["id"]: item for item in runtime_inventory(self.root, **kwargs)}

    def test_inventory_covers_both_managed_trees(self):
        self.make("acp-profiles/omp/chat-a/blob", b"x" * 10)
        self.make("omp-sdk-profiles/card-1/chat-b/blob", b"x" * 20)
        self.make("native-profiles/chat-c/rollout.jsonl", b"x" * 30)
        self.make(f"scratch/{MIND}/20261221T000000Z-task1/out.txt", b"x" * 40)
        items = self.items()
        self.assertEqual(
            sorted(items),
            ["acp-profiles/omp/chat-a", "native-profiles/chat-c",
             "omp-sdk-profiles/card-1/chat-b", f"scratch/{MIND}/20261221T000000Z-task1"])
        self.assertEqual(items["acp-profiles/omp/chat-a"]["runtime"], "omp")
        self.assertEqual(items["acp-profiles/omp/chat-a"]["conversation"], "chat-a")
        self.assertEqual(items["omp-sdk-profiles/card-1/chat-b"]["kind"], "workbench")
        self.assertEqual(items["native-profiles/chat-c"]["runtime"], None)
        self.assertEqual(items["native-profiles/chat-c"]["bytes"], 30)
        scratch = items[f"scratch/{MIND}/20261221T000000Z-task1"]
        self.assertEqual((scratch["kind"], scratch["mind"], scratch["task"]),
                         ("scratch", MIND, "20261221T000000Z-task1"))
        self.assertTrue(scratch["created"] and scratch["used"])
        self.assertTrue(all(item["deletable"] for item in items.values()))

    def test_ide_tmp_and_sealed_checkpoints_are_never_deletable(self):
        self.make("acp-profiles/omp/chat-a/ide-tmp/scratch.db")
        self.make("acp-profiles/omp/chat-b/session.jsonl")
        items = self.items(resumable={"chat-b"})
        self.assertEqual(items["acp-profiles/omp/chat-a"]["state"], "retained")
        self.assertIn("ide-tmp", items["acp-profiles/omp/chat-a"]["reason"])
        self.assertEqual(items["acp-profiles/omp/chat-b"]["state"], "resumable")
        for item_id in ("acp-profiles/omp/chat-a", "acp-profiles/omp/chat-b"):
            self.assertFalse(items[item_id]["deletable"], item_id)
            with self.assertRaises(ValueError):
                delete_runtime_items(self.root, [item_id], resumable={"chat-b"})
            self.assertTrue((self.root / item_id).is_dir(), item_id)

    def test_a_live_conversation_is_active_and_unreadable_state_retains_everything(self):
        self.make("acp-profiles/omp/chat-a/session.jsonl")
        items = self.items(live={"chat-a"})
        self.assertEqual(items["acp-profiles/omp/chat-a"]["state"], "active")
        with self.assertRaises(ValueError):
            delete_runtime_items(self.root, ["acp-profiles/omp/chat-a"], live={"chat-a"})
        blocked = self.items(blocked="a mind's conversation store could not be read")
        self.assertEqual(blocked["acp-profiles/omp/chat-a"]["state"], "retained")
        self.assertFalse(blocked["acp-profiles/omp/chat-a"]["deletable"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "the live-process scan reads /proc")
    def test_live_process_scan_finds_the_conversation_it_names(self):
        self.assertEqual(live_conversations({CHAT}), set())
        process = subprocess.Popen(["/bin/sh", "-c", f"sleep 30 # {CHAT}"])
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)
        deadline = time.monotonic() + 5
        while CHAT not in live_conversations({CHAT}) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn(CHAT, live_conversations({CHAT}))

    def test_deletion_removes_only_the_validated_subtree(self):
        self.make("acp-profiles/omp/chat-a/blob", b"x" * 7)
        self.make("acp-profiles/omp/chat-b/blob", b"x" * 9)
        removed = delete_runtime_items(self.root, ["acp-profiles/omp/chat-a"])
        self.assertEqual(removed, [{"id": "acp-profiles/omp/chat-a", "kind": "acp", "bytes": 7}])
        self.assertFalse((self.root / "acp-profiles/omp/chat-a").exists())
        self.assertTrue((self.root / "acp-profiles/omp/chat-b/blob").is_file())
        # Every id is validated before the first removal, so a bad one changes nothing.
        with self.assertRaises(ValueError):
            delete_runtime_items(self.root, ["acp-profiles/omp/chat-b", "acp-profiles/omp/chat-b/../"])
        self.assertTrue((self.root / "acp-profiles/omp/chat-b/blob").is_file())
        with self.assertRaises(ValueError):
            delete_runtime_items(self.root, ["acp-profiles/omp"])
        self.assertTrue((self.root / "acp-profiles/omp").is_dir())

    def test_scratch_items_are_deletable_by_id(self):
        task = self.make(f"scratch/{MIND}/20261221T000000Z-task1/out.txt", b"x" * 5)
        removed = delete_runtime_items(self.root, [f"scratch/{MIND}/20261221T000000Z-task1"])
        self.assertEqual(removed[0]["kind"], "scratch")
        self.assertEqual(removed[0]["bytes"], 5)
        self.assertFalse(task.parent.exists())

    @unittest.skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_symlinks_cannot_escape_the_managed_root(self):
        outside = self.make("outside/keep.txt", b"keep")
        profile = self.make("acp-profiles/omp/chat-a/blob", b"x")
        (profile.parent / "escape").symlink_to(outside.parent, target_is_directory=True)
        (self.root / "acp-profiles/omp/link").symlink_to(outside.parent, target_is_directory=True)
        items = self.items()
        self.assertNotIn("acp-profiles/omp/link", items)
        with self.assertRaises(ValueError):
            delete_runtime_items(self.root, ["acp-profiles/omp/link"])
        removed = delete_runtime_items(self.root, ["acp-profiles/omp/chat-a"])
        self.assertGreater(removed[0]["bytes"], 0)  # the link counts, its target does not
        self.assertTrue(outside.is_file())
        # A symlinked store is not a managed root at all.
        store = self.root / "native-profiles"
        store.symlink_to(outside.parent, target_is_directory=True)
        self.assertEqual(self.items(), {})
        with self.assertRaises(ValueError):
            delete_runtime_items(self.root, ["native-profiles/keep.txt"])

    def test_chat_state_reports_running_and_owed_conversations(self):
        missing = self.root / "chat-absent.sqlite3"
        self.assertEqual(chat_state(missing), (set(), set(), True))
        store = self.root / "chat-present.sqlite3"
        with closing(sqlite3.connect(store)) as db:
            db.execute("CREATE TABLE turns(chat TEXT, state TEXT, continuation TEXT)")
            db.execute("CREATE TABLE pending_decisions(conversation TEXT, state TEXT)")
            db.execute("INSERT INTO turns VALUES(?,?,?)", (CHAT, "running", "started"))
            db.execute("INSERT INTO turns VALUES(?,?,?)", ("c" * 32, "complete", "pending"))
            db.execute("INSERT INTO pending_decisions VALUES(?,?)", ("d" * 32, "pending"))
            db.execute("INSERT INTO pending_decisions VALUES(?,?)", ("e" * 32, "answered"))
            db.commit()
        running, owed, readable = chat_state(store)
        self.assertTrue(readable)
        self.assertEqual(running, {CHAT})
        self.assertEqual(owed, {"c" * 32, "d" * 32})
        corrupt = self.root / "chat-corrupt.sqlite3"
        corrupt.write_bytes(b"not a database")
        self.assertEqual(chat_state(corrupt), (set(), set(), False))

    def test_runtime_state_reads_every_registered_mind(self):
        library = _Library(self.root, [MIND, "c" * 32])
        with closing(sqlite3.connect(self.root / f"chat-{MIND}.sqlite3")) as db:
            db.execute("CREATE TABLE turns(chat TEXT, state TEXT, continuation TEXT)")
            db.execute("CREATE TABLE pending_decisions(conversation TEXT, state TEXT)")
            db.execute("INSERT INTO turns VALUES(?,?,?)", (CHAT, "complete", "pending"))
            db.commit()
        running, owed, blocked = runtime_state(library)
        self.assertEqual((running, owed, blocked), (set(), {CHAT}, None))
        (self.root / f"chat-{'c' * 32}.sqlite3").write_bytes(b"not a database")
        running, owed, blocked = runtime_state(library)
        self.assertEqual(running, set())
        self.assertIsNotNone(blocked)


if __name__ == "__main__":
    unittest.main()

"""The Settings storage surface and the relocated Memories widgets (contract §8).

Acceptance 10 pins the read-only projection Mercury consumes and the absence of
any write surface behind it. Acceptance 11 keeps the Mycelium association ledger
untouched by the read paths the widgets use, and pins the markup and attributes
the storage script binds to.
"""
from contextlib import closing
from html.parser import HTMLParser
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

from backup_scheduler import BackupScheduler
from host import DASHBOARD_WRITES, Handler
from memories import Library

SOURCE = Path(os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE", Path.home() / "Ninereeds/Mycelium"))
INDEX = Path(__file__).resolve().parent.parent / "public" / "index.html"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class Outline(HTMLParser):
    """Each element's id, attributes and ancestor ids, for structural assertions."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.open = []
        self.parents = {}
        self.attrs = {}

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        element_id = attributes.get("id")
        if element_id and element_id not in self.attrs:
            self.attrs[element_id] = attributes
            self.parents[element_id] = [name for _, name in self.open if name]
        if tag not in VOID:
            self.open.append((tag, element_id))

    def handle_endtag(self, tag):
        for position in range(len(self.open) - 1, -1, -1):
            if self.open[position][0] == tag:
                del self.open[position:]
                return


class StorageSurfaceTest(unittest.TestCase):
    """Acceptance 11: the read paths and the relocated Memories markup."""

    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "data"
        self.mycelium = Path(self._tmp.name) / "mycelium"
        self.library = Library(self.root, SOURCE, mycelium_root=self.mycelium)
        self.scope = self.library.start_personal_ai("Alpha")["id"]

    def ledger(self):
        """The association rows in the mind's Mycelium store, in a stable order."""
        with closing(sqlite3.connect(self.library.store_path(self.scope))) as db:
            return db.execute(
                "SELECT a, b, used, confirmed, weight FROM associations ORDER BY a, b"
            ).fetchall()

    def seed_ledger(self, first, second):
        """Install the ledger with one existing pair, so a write would be visible."""
        module = self.library.associations
        if module is None:
            self.skipTest("The Mycelium checkout predates the association ledger")
        low, high = sorted((first, second))
        stamp = "2026-01-01T00:00:00+00:00"
        with closing(sqlite3.connect(self.library.store_path(self.scope))) as db, db:
            for statement in module.SCHEMA:
                db.execute(statement)
            db.execute(
                "INSERT INTO associations (a, b, used, confirmed, weight, first_time, updated)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)", (low, high, 0, 1, 2.0, stamp, stamp))

    def test_recall_and_inspect_leave_the_association_ledger_untouched(self):
        first = self.library.capture(self.scope, "the kettle lives in the cupboard",
                                     operation_id="ui-1", provenance={"scopeId": self.scope, "origin": "widget"})
        second = self.library.capture(self.scope, "the cupboard is by the window", operation_id="ui-2")
        self.seed_ledger(first["id"], second["id"])
        before = self.ledger()
        self.assertEqual([(row[2], row[3], row[4]) for row in before], [(0, 1, 2.0)])
        found = self.library.memories(self.scope, "kettle")
        self.assertEqual(found[0]["text"], "the kettle lives in the cupboard")
        self.assertIn("the cupboard is by the window", [entry["text"] for entry in found])
        detail = self.library.inspect(self.scope, found[0]["id"])
        self.assertEqual(detail["text"], "the kettle lives in the cupboard")
        self.assertEqual(detail["source"], "control-room")
        self.assertEqual([cell["id"] for cell in detail["cells"]], [found[0]["id"]])
        self.assertEqual(detail["links"], [])
        self.assertEqual(detail["provenance"], {"scopeId": self.scope, "origin": "widget"})
        self.assertEqual(self.ledger(), before)

    def test_the_memories_widgets_live_in_the_settings_storage_panel(self):
        outline = Outline()
        outline.feed(INDEX.read_text(encoding="utf-8"))
        self.assertNotIn("workbench", outline.attrs)
        for element_id in ("memory-widgets", "remember-form", "recall-form", "ask-form",
                           "remember-panel", "recall-panel", "ask-panel"):
            lineage = outline.parents[element_id]
            self.assertIn("storage-panel-memories", lineage)
            self.assertIn("storage-settings", lineage)
            self.assertIn("settings-view", lineage)

    def test_the_location_block_and_the_move_dialogs_replace_the_legacy_form(self):
        """The destination settings, the browse/move dialogs and the progress record."""
        outline = Outline()
        outline.feed(INDEX.read_text(encoding="utf-8"))
        for element_id in ("storage-location", "storage-location-status", "storage-root-form",
                           "storage-root-path", "storage-root-browse", "storage-root-status",
                           "storage-root-error", "storage-root-check", "storage-migrate",
                           "storage-discover", "storage-discovery"):
            self.assertIn(element_id, outline.attrs)
            self.assertIn("storage-panel-minds", outline.parents[element_id])
        # One relocation at a time: the move is offered only after a destination
        # has been checked, so it starts disabled.
        self.assertIn("disabled", outline.attrs["storage-migrate"])
        for dialog, ids in (
            ("storage-browse-dialog", ("storage-browse-title", "storage-browse-path", "storage-browse-list",
                                       "storage-browse-error", "storage-browse-up", "storage-browse-home",
                                       "storage-browse-choose", "storage-browse-cancel")),
            ("storage-migrate-dialog", ("storage-migrate-title", "storage-migrate-target", "storage-migrate-notes",
                                        "storage-migrate-error", "storage-migrate-move", "storage-migrate-backup",
                                        "storage-migrate-connect", "storage-migrate-cancel")),
            ("storage-progress", ("storage-progress-title", "storage-progress-summary", "storage-progress-steps",
                                  "storage-progress-error", "storage-progress-reload", "storage-progress-close")),
        ):
            self.assertIn(dialog, outline.attrs)
            for element_id in ids:
                self.assertIn(dialog, outline.parents[element_id])
        self.assertEqual(outline.parents["storage-progress-steps"], ["storage-progress"])
        self.assertIn("hidden", outline.attrs["storage-progress-reload"])
        self.assertIn("hidden", outline.attrs["storage-progress-close"])
        # The onboarding dialog hands the operator to the destination settings.
        for element_id in ("storage-upgrade-title", "storage-review", "storage-later"):
            self.assertIn("storage-upgrade", outline.parents[element_id])
        # The qualified, dry-run-only form and its wording are gone.
        self.assertNotIn("storage-root-save", outline.attrs)
        self.assertNotIn("migration-plan", outline.attrs)
        self.assertNotIn("Migration is disabled pending qualification", INDEX.read_text(encoding="utf-8"))

    def test_the_storage_panel_tabs_bind_their_panels(self):
        outline = Outline()
        outline.feed(INDEX.read_text(encoding="utf-8"))
        for name in ("minds", "backups", "runtime", "memories"):
            panel = f"storage-panel-{name}"
            self.assertIn(panel, outline.attrs)
            tab = outline.attrs[f"storage-tab-{name}"]
            self.assertEqual(tab["data-storage-tab"], name)
            self.assertEqual(tab["aria-controls"], panel)
            self.assertEqual(tab["role"], "tab")
            self.assertEqual(outline.attrs[panel]["role"], "tabpanel")
            self.assertEqual(outline.attrs[panel]["aria-labelledby"], f"storage-tab-{name}")
        self.assertNotIn("hidden", outline.attrs["storage-panel-minds"])
        for name in ("backups", "runtime", "memories"):
            self.assertIn("hidden", outline.attrs[f"storage-panel-{name}"])


class StorageRouteTest(unittest.TestCase):
    """Acceptance 10: the data-driven settings section reads, never writes."""

    def setUp(self):
        if not (SOURCE / "mycelium" / "store.py").is_file():
            self.skipTest("Set CONTROL_ROOM_MYCELIUM_SOURCE to the current Mycelium checkout")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "data"
        self.mycelium = Path(self._tmp.name) / "mycelium"
        self.library = Library(self.root, SOURCE, mycelium_root=self.mycelium)
        self.scope = self.library.start_personal_ai("Alpha")["id"]
        self.handler = Handler.__new__(Handler)
        self.handler.server = SimpleNamespace(library=self.library)

    def api(self, method, path, body=None):
        self.handler.command = method
        self.handler.body = Mock(return_value=body or {})
        self.handler.json = Mock()
        self.handler.configuration(path)
        return self.handler.json.call_args.args[1]

    @staticmethod
    def schedulers():
        return [thread.name for thread in threading.enumerate()].count("backup-scheduler")

    def test_storage_projection_is_read_only(self):
        status = self.api("GET", "/api/storage")
        self.assertEqual(status["roots"]["mycelium"], str(self.library.mycelium_root))
        self.assertEqual(status["roots"]["data"], str(self.root))
        for key in ("myceliumRoot", "backupRoot", "backupIntervalHours", "backupRetention"):
            self.assertIn(key, status["settings"])
        self.assertIn("policy", status["backups"])
        self.assertEqual([row["id"] for row in status["backups"]["minds"]], [self.scope])
        self.assertIsNone(status["backups"]["minds"][0]["lastBackup"])
        self.assertIsNone(status["schedule"])
        self.assertIn("service", status)
        self.library.backup_mind(self.scope)
        archived = self.api("GET", "/api/storage")
        row = archived["backups"]["minds"][0]
        self.assertTrue(row["lastBackup"])
        self.assertEqual(row["verified"], 1)
        with self.assertRaises(KeyError):
            self.api("POST", "/api/storage")
        self.assertFalse(any(method == "GET" and pattern.fullmatch("/api/storage")
                             for method, pattern in DASHBOARD_WRITES))

    def test_the_cutover_route_forwards_the_migration_flag(self):
        with mock.patch.object(self.library, "launch_cutover",
                               return_value={"started": True}) as launch:
            payload = self.api("POST", "/api/storage/cutover",
                               {"target": "/new", "migrate": True, "scope": self.scope})
        self.assertEqual(payload, {"started": True})
        self.assertEqual(launch.call_args.args, ("/new",))
        self.assertEqual(launch.call_args.kwargs["scopes"], [self.scope])
        self.assertTrue(launch.call_args.kwargs["migrate"])

    def test_only_one_backup_scheduler_runs_at_a_time(self):
        baseline = self.schedulers()
        library = Library(Path(self._tmp.name) / "second", SOURCE)
        self.assertEqual(self.schedulers(), baseline)
        scheduler = BackupScheduler(library, library.root, autostart=True)
        try:
            self.assertEqual(self.schedulers(), baseline + 1)
        finally:
            scheduler.close()
        self.assertFalse(scheduler._worker.is_alive())
        self.assertEqual(self.schedulers(), baseline)


if __name__ == "__main__":
    unittest.main()

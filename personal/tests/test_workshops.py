"""Per-mind workshop directories: naming, creation, the log and the host route.

The directory is housekeeping storage the operator's mind keeps its working
artefacts in, so what matters is that each mind gets its own distinct absolute
path, that the directory and its household log appear on demand without ever
overwriting an existing log, that the agent's bootstrap names the same path, and
that the host publishes it for Mercury.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import workshops
from core_presets import identity_anchor
from host import Handler
from memories import InputError

IDENTITY = {"id": "a" * 32, "name": "Ninereeds"}
MIND = {"id": "b" * 32, "name": "Vesta"}


class WorkshopDirectoryTest(unittest.TestCase):
    """The location itself: slug, path, creation and the log."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(workshops, "INSTALL_ROOT", Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_slug_reduces_a_display_name(self):
        self.assertEqual(workshops.slug("Ninereeds"), "ninereeds")
        self.assertEqual(workshops.slug("Vesta"), "vesta")
        self.assertEqual(workshops.slug("  DS 4.1 Flash  "), "ds-4-1-flash")

    def test_slug_falls_back_to_a_distinct_stable_name(self):
        first = workshops.slug("ニニ")
        self.assertTrue(first.startswith("mind-"), first)
        self.assertEqual(first, workshops.slug("ニニ"))
        self.assertNotEqual(first, workshops.slug("ヴェスタ"))

    def test_slug_refuses_an_absent_name(self):
        for value in (None, "", "   ", 7):
            with self.assertRaises(InputError):
                workshops.slug(value)

    def test_path_for_is_distinct_per_mind_and_creates_nothing(self):
        ninereeds = workshops.path_for("Ninereeds")
        vesta = workshops.path_for("Vesta")
        self.assertEqual(ninereeds, Path(self.tmp.name) / "workshops" / "ninereeds")
        self.assertNotEqual(ninereeds, vesta)
        self.assertFalse(ninereeds.exists())

    def test_ensure_creates_the_directory_and_its_log_once(self):
        path = workshops.ensure("Ninereeds")
        self.assertEqual(path, workshops.path_for("Ninereeds"))
        log = path / workshops.LOG
        self.assertTrue(log.is_file())
        self.assertIn("Ninereeds", log.read_text(encoding="utf-8"))
        # A log that already exists — the operator's or a parallel turn's — stands.
        log.write_text("mine", encoding="utf-8")
        self.assertEqual(workshops.ensure("Ninereeds"), path)
        self.assertEqual(log.read_text(encoding="utf-8"), "mine")

    def test_ensure_keeps_two_minds_apart(self):
        ninereeds, vesta = workshops.ensure("Ninereeds"), workshops.ensure("Vesta")
        self.assertNotEqual(ninereeds, vesta)
        self.assertTrue((ninereeds / workshops.LOG).is_file())
        self.assertTrue((vesta / workshops.LOG).is_file())

    def test_the_bootstrap_names_the_absolute_workshop_path(self):
        path = workshops.ensure(IDENTITY["name"])
        anchor = identity_anchor(IDENTITY, workshop=path)
        self.assertIn("You are Ninereeds.", anchor)
        self.assertIn(str(path), anchor)
        self.assertIn(workshops.LOG, anchor)
        self.assertNotIn("workshop", identity_anchor(IDENTITY))

    def test_an_invalid_identity_is_still_refused_with_a_workshop(self):
        with self.assertRaises(InputError):
            identity_anchor({"id": "nope", "name": "Ninereeds"}, workshop=workshops.ensure("Ninereeds"))


class WorkshopRouteTest(unittest.TestCase):
    """``GET /api/workshop``: the answer Mercury reads, and its refusal."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = patch.object(workshops, "INSTALL_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def handler(self, mind=MIND, command="GET"):
        handler = Handler.__new__(Handler)
        handler.command = command
        handler.json = Mock()
        library = Mock()
        library.personal_ai.return_value = mind
        handler.server = SimpleNamespace(library=library)
        return handler

    def test_the_route_publishes_the_minds_own_path_note_and_identity(self):
        handler = self.handler()
        self.assertTrue(handler.configuration("/api/workshop"))
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["workshop"], str(self.root / "workshops" / "vesta"))
        self.assertEqual(payload["mind"], {"id": MIND["id"], "name": "Vesta"})
        self.assertEqual(payload["instruction"], workshops.instruction(Path(payload["workshop"])))
        self.assertTrue((Path(payload["workshop"]) / workshops.LOG).is_file())

    def test_a_host_with_no_mind_publishes_nothing(self):
        handler = self.handler(mind=None)
        handler.configuration("/api/workshop")
        self.assertEqual(handler.json.call_args.args,
                         (200, {"version": 1, "workshop": None, "mind": None, "instruction": None}))

    def test_the_route_is_a_read(self):
        handler = self.handler(command="POST")
        with self.assertRaises(KeyError):
            handler.configuration("/api/workshop")


if __name__ == "__main__":
    unittest.main()

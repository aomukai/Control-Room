"""Run with PYTHONPATH=personal python3 -m unittest discover -s personal/tests.

The memory notice never blocks a turn. An ``allow`` row here records only that
the user asked not to be reminded again for one core card and destination.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest

from memories import InputError
from memory_access import MemoryAccess


class CardMemoryNoticeTest(unittest.TestCase):
    def test_an_allow_row_mutes_only_its_card_and_destination(self):
        with TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.sqlite3"
            access = MemoryAccess(catalog)
            self.assertFalse(access.muted("sol", "openai"))
            access.remember("sol", "openai")
            restored = MemoryAccess(catalog)
            self.assertTrue(restored.muted("sol", "openai"))
            self.assertFalse(restored.muted("sol", "another-destination"))
            self.assertFalse(restored.muted("astra", "openai"))
            self.assertEqual("allow", restored.remembered("sol", "openai"))
            self.assertIsNone(restored.remembered("sol", "another-destination"))

    def test_forget_clears_the_preference(self):
        with TemporaryDirectory() as directory:
            access = MemoryAccess(Path(directory) / "catalog.sqlite3")
            access.remember("sol", "openai")
            access.forget("sol")
            self.assertFalse(access.muted("sol", "openai"))
            self.assertIsNone(access.remembered("sol", "openai"))

    def test_a_saved_card_is_required_to_remember(self):
        with TemporaryDirectory() as directory:
            access = MemoryAccess(Path(directory) / "catalog.sqlite3")
            for card in (None, ""):
                with self.assertRaises(InputError):
                    access.remember(card, "openai")
            self.assertIsNone(access.remembered(None, "openai"))
            self.assertFalse(access.muted(None, "openai"))

    def test_a_legacy_deny_row_is_inert_and_never_muted(self):
        with TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.sqlite3"
            access = MemoryAccess(catalog)
            with sqlite3.connect(catalog) as db:
                db.execute("INSERT INTO core_memory_access VALUES (?,?,?)", ("astra", "openai", "deny"))
            # A row an older build wrote to refuse access no longer refuses it:
            # the notice is shown and the turn runs.
            self.assertFalse(access.muted("astra", "openai"))
            self.assertEqual("deny", access.remembered("astra", "openai"))

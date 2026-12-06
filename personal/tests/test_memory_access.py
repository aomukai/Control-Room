"""Run with PYTHONPATH=personal python3 -m unittest discover -s personal/tests."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from memory_access import MemoryAccess


class CardMemoryAccessTest(unittest.TestCase):
    def test_remembered_decision_belongs_to_the_card_and_destination(self):
        with TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.sqlite3"
            access = MemoryAccess(catalog)
            access.choose("sol", "openai", "allow", True)
            access.choose("astra", "openai", "deny", True)
            restored = MemoryAccess(catalog)
            self.assertTrue(restored.allowed("openai", card_id="sol"))
            self.assertFalse(restored.allowed("openai", card_id="astra"))
            self.assertIsNone(restored.remembered("sol", "another-destination"))
            restored.forget("astra")
            self.assertIsNone(restored.remembered("astra", "openai"))
            self.assertEqual("allow", restored.remembered("sol", "openai"))

    def test_temporary_grant_cannot_be_reused_by_another_card(self):
        with TemporaryDirectory() as directory:
            access = MemoryAccess(Path(directory) / "catalog.sqlite3")
            grant = access.choose("sol", "openai", "allow", False)
            self.assertTrue(access.allowed("openai", grant, card_id="sol"))
            self.assertFalse(access.allowed("openai", grant, card_id="astra"))
            self.assertFalse(access.allowed("somewhere-else", grant, card_id="sol"))
            self.assertFalse(access.allowed("openai", grant))
            self.assertIsNone(access.remembered("sol", "openai"))
            access.release(grant)
            self.assertFalse(access.allowed("openai", grant, card_id="sol"))

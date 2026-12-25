"""Tests for saved and shipped provider templates."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from memories import InputError
from provider_templates import ProviderTemplates


class ProviderTemplatesTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = ProviderTemplates(self.root)

    def test_builtin_and_local_templates_roundtrip(self):
        builtins = self.store.list()
        self.assertTrue(any(row["name"] == "OpenAI" and row["builtin"] for row in builtins))
        self.assertTrue(all(row["baseUrl"].endswith("/v1") for row in builtins))

        created = self.store.create({"name": "Example", "baseUrl": "https://api.example.com/v1"})
        self.assertEqual(created["name"], "Example")
        self.assertFalse(created["builtin"])
        self.assertEqual(len(created["id"]), 32)
        self.assertEqual(self.store.status()["templates"][-1], created)

        removed = self.store.remove(created["id"])
        self.assertEqual(removed["templates"], builtins)

    def test_validation_and_duplicates(self):
        with self.assertRaises(InputError):
            self.store.create({"name": "OpenAI", "baseUrl": "https://api.example.com/v1"})
        with self.assertRaises(InputError):
            self.store.create({"name": "Bad", "baseUrl": "http://remote.example.com/v1"})
        with self.assertRaises(InputError):
            self.store.remove("builtin:0")
        self.store.create({"name": "Example", "baseUrl": "https://api.example.com/v1"})
        with self.assertRaises(InputError):
            self.store.create({"name": "Example", "baseUrl": "https://api.other.example/v1"})

    def test_saved_templates_are_private(self):
        self.store.create({"name": "Example", "baseUrl": "https://api.example.com/v1"})
        path = self.root / "provider-templates.local.json"
        if sys.platform != "win32":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        document = json.loads(path.read_text())
        self.assertNotIn("apiKey", json.dumps(document))

    def test_caps_are_configurable_and_keep_the_file_check(self):
        from provider_templates import max_file, max_templates
        with patch.dict(os.environ, {"CONTROL_ROOM_PROVIDER_TEMPLATES_MAX": "1"}):
            self.assertEqual(max_templates(), 1)
            self.store.create({"name": "One", "baseUrl": "https://one.example/v1"})
            with self.assertRaises(InputError):
                self.store.create({"name": "Two", "baseUrl": "https://two.example/v1"})
        # The saved file's byte cap is configurable too; the owner-private check stays.
        with patch.dict(os.environ, {"CONTROL_ROOM_PROVIDER_TEMPLATE_FILE_MAX": "1"}):
            self.assertEqual(max_file(), 1)
            with self.assertRaises(InputError):
                ProviderTemplates(self.root)
        with patch.dict(os.environ, {"CONTROL_ROOM_PROVIDER_TEMPLATES_MAX": "0"}):
            self.assertEqual(max_templates(), 64)  # invalid values fall back

    def test_shipped_template_file_is_data_only(self):
        document = json.loads(Path(__file__).resolve().parents[1].joinpath("provider-templates.json").read_text())
        self.assertEqual(document["version"], 1)
        for row in document["templates"]:
            self.assertEqual(set(row) - {"name", "baseUrl", "note"}, set())
            self.assertTrue(row["name"] and row["baseUrl"])


if __name__ == "__main__":
    unittest.main()

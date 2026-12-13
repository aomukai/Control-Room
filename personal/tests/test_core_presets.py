"""Tests for the three-axis core card schema and its legacy migration.

Run with PYTHONPATH=personal python3 -B -m pytest personal/tests -q
"""

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from core_presets import CorePresets
from memories import InputError
from openai_provider import OpenAICompatible

LEGACY_SCHEMA = """
    CREATE TABLE presets(
        id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
        runtime TEXT NOT NULL, provider TEXT NOT NULL, model TEXT, effort TEXT
    );
    CREATE TABLE assignments(
        task TEXT PRIMARY KEY, preset TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE
    );
"""

# The three real cards, mirrored so the migration is exercised without the live data root.
REAL_CARDS = [
    ("bfd9a5b7bbd245409913893bc1168baf", "DeepSeek V4.1 Flash (OpenRouter)",
     "deepseek v4.1 flash (openrouter)", "eb6e2bf23a888b2318633df86e31d357",
     "openai-compatible", "deepseek/deepseek-v4.1-flash", None),
    ("4d1c8920960847d89babc95e77309393", "DeepSeek V4 Pro (direct)",
     "deepseek v4 pro (direct)", "4da6b7c341192c1eb8b18b564b843c46",
     "openai-compatible", "deepseek-v4-pro", None),
    ("924d80c1a5e74084b753bd8c1798cff6", "Qwen", "qwen",
     "omp-model-e394c33d8801adc9f4e502c5", "configured", None, None),
]


class _Agents:
    def choices(self, *, refresh=False):
        return [{"id": "oh-my-pi", "name": "Oh My Pi", "available": True},
                {"id": "omp-model-e394c33d8801adc9f4e502c5", "name": "Qwen", "available": True}]


def _legacy_db(root):
    path = root / "core-presets.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(LEGACY_SCHEMA)
    db.executemany("INSERT INTO presets VALUES (?,?,?,?,?,?,?)", REAL_CARDS)
    db.execute("INSERT INTO assignments VALUES ('conversation', ?)", (REAL_CARDS[2][0],))
    db.commit()
    db.close()
    return path


class MigrationTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.store.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
                              "apiKey": "sk-or-test"})
        self.path = _legacy_db(self.root)

    def test_legacy_rows_map_to_endpoint_model_cli_and_ids_survive(self):
        presets = CorePresets(self.root, _Agents(), None, self.store)
        rows = {card["id"]: card for card in presets.list()}
        self.assertEqual(set(rows), {card[0] for card in REAL_CARDS})

        flash = rows["bfd9a5b7bbd245409913893bc1168baf"]
        self.assertEqual(flash["endpoint"], "eb6e2bf23a888b2318633df86e31d357")
        self.assertEqual(flash["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(flash["cli"], "oh-my-pi")

        pro = rows["4d1c8920960847d89babc95e77309393"]
        self.assertEqual(pro["endpoint"], "4da6b7c341192c1eb8b18b564b843c46")
        self.assertEqual(pro["model"], "deepseek-v4-pro")
        self.assertEqual(pro["cli"], "oh-my-pi")

        qwen = rows["924d80c1a5e74084b753bd8c1798cff6"]
        self.assertIsNone(qwen["endpoint"])
        self.assertIsNone(qwen["model"])
        self.assertEqual(qwen["cli"], "omp-model-e394c33d8801adc9f4e502c5")

        # The assignment row is preserved across the rebuild.
        self.assertEqual(presets.assignments()["conversation"], "924d80c1a5e74084b753bd8c1798cff6")

    def test_migration_is_idempotent(self):
        CorePresets(self.root, _Agents(), None, self.store).list()
        second = CorePresets(self.root, _Agents(), None, self.store).list()
        self.assertEqual(len(second), 3)
        with sqlite3.connect(self.path) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(presets)")}
        self.assertTrue({'sealed_at', 'migrated', 'parent_id', 'archived'} <= columns)
        self.assertTrue(all(card['sealOrigin'] == 'migration' and card['sealedAt'] for card in second))

    def test_migration_defaults_internet_on_for_existing_rows(self):
        # Legacy rows carry no internet flag; the migration adds the column with
        # a 1 default so every existing card keeps web access on.
        rows = {card["id"]: card for card in CorePresets(self.root, _Agents(), None, self.store).list()}
        for card in rows.values():
            self.assertIs(card["internet"], True)
        with sqlite3.connect(self.path) as db:
            values = {row[0] for row in db.execute("SELECT internet FROM presets")}
        self.assertEqual(values, {1})

    def test_chatgpt_plan_row_maps_to_codex_cli(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO presets VALUES (?,?,?,?,?,?,?)",
                       ("a" * 32, "Plan", "plan", "chatgpt-plan", "chatgpt-plan", "gpt-5", None))
        card = CorePresets(self.root, _Agents(), None, self.store).get("a" * 32)
        self.assertIsNone(card["endpoint"])
        self.assertEqual(card["model"], "gpt-5")
        self.assertEqual(card["cli"], "codex")
        self.assertEqual(card["provider"], "chatgpt-plan")


class NewSchemaTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.presets = CorePresets(self.root, None, None)

    def test_fresh_database_has_new_columns(self):
        self.presets.list()
        with sqlite3.connect(self.root / "core-presets.sqlite3") as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(presets)")}
        self.assertTrue({'endpoint', 'model', 'cli', 'internet', 'sealed_at'} <= columns)

    def test_internet_defaults_on_and_round_trips(self):
        card = self.presets.create({"name": "Online"})
        self.assertIs(card["internet"], True)
        offline = self.presets.create({"name": "Local", "internet": False})
        self.assertIs(offline["internet"], False)
        clone = self.presets.create({'name': 'Copy', 'parentId': offline['id']})
        self.assertFalse(clone['internet'])
        self.assertEqual(clone['parentId'], offline['id'])
        self.assertNotEqual(clone['id'], offline['id'])

    def test_name_is_the_only_required_field(self):
        card = self.presets.create({"name": "Bare"})
        self.assertEqual(card, {**card, "endpoint": None, "model": None, "cli": None})
        with self.assertRaises(InputError):
            self.presets.create({"name": "   "})

    def test_unknown_field_is_rejected(self):
        with self.assertRaises(InputError):
            self.presets.create({"name": "X", "runtimeId": "old"})

    def test_archive_retains_history_only(self):
        card = self.presets.create({'name': 'Later'})
        key = card['id']
        self.presets.assign('conversation', key)
        self.presets.archive(key)
        self.assertEqual(self.presets.lookup(key), {**card, 'archived': True})
        self.assertEqual(self.presets.list(), [])
        self.assertIsNone(self.presets.assignments()['conversation'])
        with self.assertRaises(InputError):
            self.presets.get(key)
        with self.assertRaises(KeyError):
            self.presets.assign('conversation', key)


class ConcurrentMigrationTest(unittest.TestCase):
    """The app opens several connections at once; the migration must not race."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.store.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
                              "apiKey": "sk-or-test"})
        _legacy_db(self.root)

    def test_parallel_opens_keep_endpoint_and_cli(self):
        results, errors = [], []
        barrier = threading.Barrier(4)

        def worker():
            try:
                barrier.wait()
                presets = CorePresets(self.root, _Agents(), None, self.store)
                results.append({card["name"]: card for card in presets.list()})
            except Exception as error:  # noqa: BLE001 - surfaced via the assertion below
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        for rows in results:
            flash = rows["DeepSeek V4.1 Flash (OpenRouter)"]
            self.assertEqual(flash["endpoint"], "eb6e2bf23a888b2318633df86e31d357")
            self.assertEqual(flash["cli"], "oh-my-pi")
            self.assertEqual(rows["Qwen"]["cli"], "omp-model-e394c33d8801adc9f4e502c5")


if __name__ == "__main__":
    unittest.main()

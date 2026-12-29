"""Tests for the three-axis core card schema and its legacy migration.

Run with PYTHONPATH=personal python3 -B -m pytest personal/tests -q
"""

from contextlib import closing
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


INSTALLED_SCHEMA = """
    CREATE TABLE presets(
        id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
        endpoint TEXT, model TEXT, cli TEXT, internet INTEGER NOT NULL DEFAULT 1,
        parent_id TEXT REFERENCES presets(id), archived INTEGER NOT NULL DEFAULT 0,
        migrated INTEGER NOT NULL DEFAULT 0, sealed_at TEXT
    );
    CREATE TABLE assignments(
        task TEXT PRIMARY KEY, preset TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE
    );
"""


def _installed_db(root):
    """A store as an existing install leaves it: sealed columns on top of the old
    column-level UNIQUE on name_key."""
    path = root / "core-presets.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(INSTALLED_SCHEMA)
        db.execute("INSERT INTO presets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   ("a" * 32, "Qwen・Local", "qwen・local", None, None, None, 1, None, 0, 0,
                    "2026-12-01 00:00:00"))
        db.execute("INSERT INTO presets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   ("b" * 32, "Old name", "old name", None, None, None, 1, "a" * 32, 1, 1,
                    "2026-12-02 00:00:00"))
        db.execute("INSERT INTO assignments VALUES ('conversation', ?)", ("a" * 32,))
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
        with closing(sqlite3.connect(self.path)) as db, db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(presets)")}
        self.assertTrue({'sealed_at', 'migrated', 'parent_id', 'archived'} <= columns)
        self.assertTrue(all(card['sealOrigin'] == 'migration' and card['sealedAt'] for card in second))

    def test_migration_defaults_internet_on_for_existing_rows(self):
        # Legacy rows carry no internet flag; the migration adds the column with
        # a 1 default so every existing card keeps web access on.
        rows = {card["id"]: card for card in CorePresets(self.root, _Agents(), None, self.store).list()}
        for card in rows.values():
            self.assertIs(card["internet"], True)
        with closing(sqlite3.connect(self.path)) as db, db:
            values = {row[0] for row in db.execute("SELECT internet FROM presets")}
        self.assertEqual(values, {1})

    def test_chatgpt_plan_row_maps_to_codex_cli(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO presets VALUES (?,?,?,?,?,?,?)",
                       ("a" * 32, "Plan", "plan", "chatgpt-plan", "chatgpt-plan", "gpt-5", None))
        card = CorePresets(self.root, _Agents(), None, self.store).get("a" * 32)
        self.assertIsNone(card["endpoint"])
        self.assertEqual(card["model"], "gpt-5")
        self.assertEqual(card["cli"], "codex")
        self.assertEqual(card["provider"], "chatgpt-plan")

    def test_archived_name_is_reusable_after_legacy_migration(self):
        presets = CorePresets(self.root, _Agents(), None, self.store)
        presets.archive(REAL_CARDS[2][0])  # the "Qwen" card
        replacement = presets.create({"name": "Qwen"})
        self.assertEqual(replacement["name"], "Qwen")
        self.assertFalse(replacement["archived"])
        archived = presets.lookup(REAL_CARDS[2][0])
        self.assertTrue(archived["archived"])
        self.assertEqual(archived["cli"], "omp-model-e394c33d8801adc9f4e502c5")


class NewSchemaTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.presets = CorePresets(self.root, None, None)

    def test_fresh_database_has_new_columns(self):
        self.presets.list()
        with closing(sqlite3.connect(self.root / "core-presets.sqlite3")) as db, db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(presets)")}
        self.assertTrue({'endpoint', 'model', 'cli', 'internet', 'context_window',
                         'max_tokens', 'sealed_at'} <= columns)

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

    def test_archived_card_does_not_reserve_its_name(self):
        original = self.presets.create({"name": "Qwen・Local"})
        self.presets.archive(original["id"])
        replacement = self.presets.create({"name": "Qwen・Local"})
        self.assertNotEqual(replacement["id"], original["id"])
        self.assertFalse(replacement["archived"])
        self.assertEqual([card["name"] for card in self.presets.list()], ["Qwen・Local"])
        archived = self.presets.lookup(original["id"])
        self.assertTrue(archived["archived"])
        self.assertEqual(archived["sealedAt"], original["sealedAt"])
        with closing(sqlite3.connect(self.root / "core-presets.sqlite3")) as db, db:
            sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='presets_active_name_key'").fetchone()[0]
        self.assertIn("archived=0", sql)

    def test_installed_store_migrates_to_scoped_uniqueness(self):
        _installed_db(self.root)
        presets = CorePresets(self.root, None, None)
        cards = {card["id"]: card for card in presets.list()}
        self.assertEqual(set(cards), {"a" * 32})
        self.assertIsNone(cards["a" * 32]["effort"])
        archived = presets.lookup("b" * 32)
        self.assertTrue(archived["archived"])
        self.assertEqual(archived["parentId"], "a" * 32)
        self.assertEqual(archived["sealOrigin"], "migration")
        self.assertEqual(presets.assignments()["conversation"], "a" * 32)
        replacement = presets.create({"name": "Old name"})
        self.assertEqual(replacement["name"], "Old name")
        with closing(sqlite3.connect(self.root / "core-presets.sqlite3")) as db, db:
            # The old column-level UNIQUE is gone: two archived rows may share a key.
            db.execute("INSERT INTO presets(id,name,name_key,endpoint,model,cli,internet,"
                       "context_window,max_tokens,effort,parent_id,archived,migrated,sealed_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("c" * 32, "Old name", "old name", None, None, None, 1, None, None, None,
                        None, 1, 0, "2026-12-03 00:00:00"))
        self.assertEqual(presets.lookup("c" * 32)["name"], "Old name")

    def test_active_duplicate_names_are_rejected(self):
        self.presets.create({"name": "Qwen"})
        with self.assertRaises(InputError) as caught:
            self.presets.create({"name": "qwen"})
        self.assertIn("already exists", str(caught.exception))

    def test_rename_changes_only_the_name(self):
        card = self.presets.create({"name": "Before", "cli": "oh-my-pi", "internet": False})
        renamed = self.presets.rename(card["id"], "After")
        self.assertEqual(renamed["name"], "After")
        self.assertEqual((renamed["endpoint"], renamed["model"], renamed["cli"]),
                         (None, None, "oh-my-pi"))
        self.assertIs(renamed["internet"], False)
        self.assertEqual(renamed["sealedAt"], card["sealedAt"])
        self.assertEqual(self.presets.lookup(card["id"])["name"], "After")

    def test_rename_collisions_and_unknown_cards(self):
        self.presets.create({"name": "Taken"})
        free = self.presets.create({"name": "Free"})
        with self.assertRaises(InputError):
            self.presets.rename(free["id"], "Taken")
        self.assertEqual(self.presets.lookup(free["id"])["name"], "Free")
        with self.assertRaises(KeyError):
            self.presets.rename("f" * 32, "Any")

    def test_rename_archived_card_keeps_history(self):
        card = self.presets.create({"name": "Ghost"})
        self.presets.archive(card["id"])
        renamed = self.presets.rename(card["id"], "Ghost II")
        self.assertEqual(renamed["name"], "Ghost II")
        self.assertTrue(renamed["archived"])
        self.assertEqual(renamed["sealedAt"], card["sealedAt"])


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


class DelegationBindingsTest(unittest.TestCase):
    """Core cards carry configurable OMP delegation bindings to other cards."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.provider = self.store.configure(
            {"name": "Local", "baseUrl": "http://127.0.0.1:18090/v1",
             "apiKey": "sk-local", "models": ["qwen4-35b", "lfm3-1.7b"]})["id"]
        self.presets = CorePresets(self.root, None, None, self.store)
        self.parent = self.presets.create(
            {"name": "Parent", "endpoint": self.provider, "model": "qwen4-35b"})
        self.child = self.presets.create(
            {"name": "LFM3 1.7B・Local", "endpoint": self.provider, "model": "lfm3-1.7b"})

    def test_scout_alias_binds_sealed_card_and_resolves_bindings(self):
        rows = self.presets.set_delegations(self.parent["id"], {"scout": self.child["id"]})
        self.assertEqual([row["role"] for row in rows], ["smol"])
        self.assertEqual(rows[0]["delegate"]["id"], self.child["id"])
        bindings = self.presets.delegation_bindings(self.parent["id"])
        self.assertEqual(bindings, {"smol": {
            "endpoint": self.provider, "model": "lfm3-1.7b",
            "contextWindow": None, "maxTokens": None, "effort": None,
            "delegateId": self.child["id"], "delegateName": "LFM3 1.7B・Local",
            "sealedAt": None, "sealOrigin": None}})

    def test_a_delegate_carries_its_own_effort_into_the_binding(self):
        # A chat-only delegate card may pin a reasoning effort (only the API
        # endpoints advertise levels); the binding must carry it so OMP can run
        # the delegated role at that level.
        openrouter = self.store.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
             "apiKey": "sk-or", "models": ["openai/gpt-5.2"]})["id"]
        effort_card = self.presets.create(
            {"name": "Effortful", "endpoint": openrouter, "model": "openai/gpt-5.2", "effort": "high"})
        self.presets.set_delegations(self.parent["id"], {"smol": effort_card["id"]})
        binding = self.presets.delegation_bindings(self.parent["id"])["smol"]
        self.assertEqual(binding["effort"], "high")

    def test_a_sealed_card_still_accepts_delegation_bindings(self):
        from memories import InputError
        # Sealing freezes the card's own connection, limits and effort, but
        # delegation bindings are separate rows, so any active card — sealed or
        # not — may point a role at a delegate that carries an endpoint and model.
        self.presets.set_delegations(self.parent["id"], {"smol": self.child["id"]})
        self.presets.seal(self.parent["id"])
        rows = self.presets.set_delegations(self.parent["id"], {"task": self.child["id"]})
        self.assertEqual([row["role"] for row in rows], ["smol", "task"])
        # The card's own fields stay frozen at seal.
        with self.assertRaises(InputError):
            self.presets.configure(self.parent["id"], {"model": "qwen4-35b"})
        self.assertEqual(set(self.presets.delegation_bindings(self.parent["id"])), {"smol", "task"})

    def test_bindings_change_whether_the_card_is_sealed_or_not(self):
        self.presets.set_delegations(self.parent["id"], {"smol": self.child["id"]})
        self.presets.seal(self.parent["id"])
        rows = self.presets.set_delegations(self.parent["id"], {"task": self.child["id"]})
        self.assertEqual([row["role"] for row in rows], ["smol", "task"])
        self.presets.unseal(self.parent["id"])
        rows = self.presets.set_delegations(self.parent["id"], {"smol": None})
        self.assertEqual([row["role"] for row in rows], ["task"])

    def test_a_sealed_delegate_carries_its_seal_state_in_the_binding(self):
        sealed = self.presets.seal(self.child["id"])
        self.assertIsNotNone(sealed["sealedAt"])
        self.presets.set_delegations(self.parent["id"], {"smol": self.child["id"]})
        binding = self.presets.delegation_bindings(self.parent["id"])["smol"]
        self.assertEqual(binding["sealedAt"], sealed["sealedAt"])
        self.assertEqual(binding["sealOrigin"], "seal")

    def test_bad_role_self_binding_and_archived_delegate_rejected(self):
        from memories import InputError
        with self.assertRaises(InputError):
            self.presets.set_delegations(self.parent["id"], {"banana": self.child["id"]})
        with self.assertRaises(InputError):
            self.presets.set_delegations(self.parent["id"], {"smol": self.parent["id"]})
        self.presets.archive(self.child["id"])
        with self.assertRaises(InputError):
            self.presets.set_delegations(self.parent["id"], {"smol": self.child["id"]})

    def test_archived_delegate_card_is_skipped_in_bindings(self):
        self.presets.set_delegations(self.parent["id"], {"smol": self.child["id"]})
        self.presets.archive(self.child["id"])
        self.assertEqual(self.presets.delegation_bindings(self.parent["id"]), {})

    def test_setting_none_removes_a_role_binding(self):
        self.presets.set_delegations(self.parent["id"],
                                     {"smol": self.child["id"], "task": self.child["id"]})
        rows = self.presets.set_delegations(self.parent["id"], {"task": None})
        self.assertEqual([row["role"] for row in rows], ["smol"])
        self.assertEqual(set(self.presets.delegation_bindings(self.parent["id"])), {"smol"})

    def test_archiving_the_parent_card_drops_its_bindings(self):
        self.presets.set_delegations(self.parent["id"], {"smol": self.child["id"]})
        self.presets.archive(self.parent["id"])
        self.assertEqual(self.presets.delegation_bindings(self.parent["id"]), {})


class CardLimitsTest(unittest.TestCase):
    """Per-card context window and max output tokens persist and move only by configure."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.provider = self.store.configure(
            {"name": "Local", "baseUrl": "http://127.0.0.1:18090/v1", "models": ["qwen4-35b"]})["id"]
        self.presets = CorePresets(self.root, None, None, self.store)

    def test_limits_round_trip_and_clone_inherits_then_diverges(self):
        parent = self.presets.create({"name": "Parent", "endpoint": self.provider,
                                      "model": "qwen4-35b", "contextWindow": 65536,
                                      "maxTokens": 2048})
        self.assertEqual((parent["contextWindow"], parent["maxTokens"]), (65536, 2048))
        clone = self.presets.create({"name": "Copy", "parentId": parent["id"]})
        self.assertEqual((clone["contextWindow"], clone["maxTokens"]), (65536, 2048))
        changed = self.presets.configure(clone["id"], {"contextWindow": 32768, "maxTokens": 1024})
        self.assertEqual((changed["contextWindow"], changed["maxTokens"]), (32768, 1024))
        self.assertEqual(self.presets.lookup(parent["id"])["contextWindow"], 65536)
        self.assertEqual(self.presets.lookup(parent["id"])["maxTokens"], 2048)
        cleared = self.presets.configure(clone["id"], {"contextWindow": None, "maxTokens": ""})
        self.assertEqual((cleared["contextWindow"], cleared["maxTokens"]), (None, None))

    def test_two_cards_on_one_model_keep_independent_limits(self):
        one = self.presets.create({"name": "One", "endpoint": self.provider, "model": "qwen4-35b",
                                   "contextWindow": 65536, "maxTokens": 4096})
        two = self.presets.create({"name": "Two", "endpoint": self.provider, "model": "qwen4-35b",
                                   "contextWindow": 131072, "maxTokens": 8192})
        self.assertEqual(self.presets.get(one["id"])["contextWindow"], 65536)
        self.assertEqual(self.presets.get(one["id"])["maxTokens"], 4096)
        self.assertEqual(self.presets.get(two["id"])["contextWindow"], 131072)
        self.assertEqual(self.presets.get(two["id"])["maxTokens"], 8192)

    def test_configure_rejects_sealed_fields_and_invalid_limits(self):
        card = self.presets.create({"name": "Sealed"})
        self.presets.seal(card["id"])
        # A sealed card is frozen except for its name: connection and limits alike.
        for row in ({"model": "other"}, {"contextWindow": 4096}, {"maxTokens": 100}):
            with self.subTest(row=row), self.assertRaises(InputError) as sealed:
                self.presets.configure(card["id"], row)
            self.assertIn("sealed", str(sealed.exception))
        renamed = self.presets.configure(card["id"], {"name": "Renamed"})
        self.assertEqual(renamed["name"], "Renamed")
        self.assertIsNone(renamed["contextWindow"])
        # An editable card validates the limits exactly as create does.
        draft = self.presets.create({"name": "Draft"})
        for bad in (0, -1, True, 1.5, "12x"):
            with self.subTest(bad=bad), self.assertRaises(InputError):
                self.presets.configure(draft["id"], {"contextWindow": bad})

    def test_migration_adds_limit_columns_and_legacy_rows_read_none(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        _legacy_db(root)
        store = OpenAICompatible(root)
        store.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
                         "apiKey": "sk-or-test"})
        presets = CorePresets(root, _Agents(), None, store)
        rows = presets.list()
        self.assertTrue(rows)
        for card in rows:
            self.assertIsNone(card["contextWindow"])
            self.assertIsNone(card["maxTokens"])
        with closing(sqlite3.connect(root / "core-presets.sqlite3")) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(presets)")}
        self.assertTrue({'context_window', 'max_tokens'} <= columns)


class VoluntarySealTest(unittest.TestCase):
    """Sealing is voluntary and reversible: a new card stays editable, sealing freezes
    everything but the name, and unsealing — or cloning — yields an editable card."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.first = self.store.configure(
            {"name": "First", "baseUrl": "http://127.0.0.1:18091/v1", "models": ["vendor/a"]})["id"]
        self.second = self.store.configure(
            {"name": "Second", "baseUrl": "http://127.0.0.1:18092/v1", "models": ["vendor/b"]})["id"]
        self.presets = CorePresets(self.root, None, None, self.store)

    def test_a_new_card_is_editable(self):
        card = self.presets.create({"name": "New"})
        self.assertIsNone(card["sealedAt"])
        self.assertIsNone(card["sealOrigin"])

    def test_an_unsealed_card_accepts_a_full_definition(self):
        card = self.presets.create({"name": "Draft", "endpoint": self.first, "model": "vendor/a"})
        changed = self.presets.configure(card["id"], {
            "endpoint": self.second, "model": "vendor/b", "cli": "oh-my-pi", "internet": False})
        self.assertEqual((changed["endpoint"], changed["model"], changed["cli"], changed["internet"]),
                         (self.second, "vendor/b", "oh-my-pi", False))
        self.assertIsNone(changed["sealedAt"])

    def test_seal_freezes_everything_but_the_name(self):
        card = self.presets.create({"name": "Freeze", "endpoint": self.first, "model": "vendor/a",
                                    "contextWindow": 8192, "maxTokens": 1024})
        sealed = self.presets.seal(card["id"])
        self.assertIsNotNone(sealed["sealedAt"])
        self.assertEqual(sealed["sealOrigin"], "seal")
        for row in ({"endpoint": self.second}, {"model": "vendor/b"}, {"cli": "oh-my-pi"},
                    {"internet": False}, {"contextWindow": 4096}, {"maxTokens": 512}):
            with self.subTest(row=row), self.assertRaises(InputError):
                self.presets.configure(card["id"], row)
        renamed = self.presets.configure(card["id"], {"name": "Frozen"})
        self.assertEqual(renamed["name"], "Frozen")
        self.assertEqual((renamed["endpoint"], renamed["model"]), (self.first, "vendor/a"))
        self.assertEqual((renamed["contextWindow"], renamed["maxTokens"]), (8192, 1024))

    def test_seal_is_idempotent_and_freezes_until_unsealed(self):
        card = self.presets.create({"name": "Once", "endpoint": self.first, "model": "vendor/a"})
        first = self.presets.seal(card["id"])
        second = self.presets.seal(card["id"])
        self.assertEqual(second["sealedAt"], first["sealedAt"])
        # No field can undo the seal: everything but the name stays frozen after a
        # rename; unseal() is the explicit way back to an editable card.
        changed = self.presets.configure(card["id"], {"name": "Still frozen"})
        self.assertEqual(changed["sealedAt"], first["sealedAt"])
        with self.assertRaises(InputError):
            self.presets.configure(card["id"], {"endpoint": None})
        self.assertEqual(self.presets.lookup(card["id"])["endpoint"], self.first)

    def test_unseal_reopens_a_card_and_a_reseal_freezes_it_again(self):
        card = self.presets.create({"name": "Reopen", "endpoint": self.first, "model": "vendor/a"})
        self.presets.seal(card["id"])
        with self.assertRaises(InputError):
            self.presets.configure(card["id"], {"endpoint": self.second})
        reopened = self.presets.unseal(card["id"])
        self.assertIsNone(reopened["sealedAt"])
        self.assertIsNone(reopened["sealOrigin"])
        changed = self.presets.configure(card["id"], {"endpoint": self.second, "model": "vendor/b"})
        self.assertEqual((changed["endpoint"], changed["model"]), (self.second, "vendor/b"))
        resealed = self.presets.seal(card["id"])
        self.assertIsNotNone(resealed["sealedAt"])
        with self.assertRaises(InputError):
            self.presets.configure(card["id"], {"endpoint": self.first})

    def test_unseal_is_idempotent_and_rejects_an_unknown_card(self):
        card = self.presets.create({"name": "Open", "endpoint": self.first, "model": "vendor/a"})
        # An editable card is returned unchanged; unsealing twice is likewise safe.
        self.assertIsNone(self.presets.unseal(card["id"])["sealedAt"])
        self.presets.seal(card["id"])
        self.assertIsNone(self.presets.unseal(card["id"])["sealedAt"])
        self.assertIsNone(self.presets.unseal(card["id"])["sealedAt"])
        with self.assertRaises(KeyError):
            self.presets.unseal("a" * 32)

    def test_cloning_a_sealed_card_makes_an_editable_copy(self):
        parent = self.presets.create({"name": "Original", "endpoint": self.first, "model": "vendor/a"})
        self.presets.seal(parent["id"])
        clone = self.presets.create({"name": "Editable", "parentId": parent["id"]})
        self.assertIsNone(clone["sealedAt"])
        self.assertEqual(clone["parentId"], parent["id"])
        self.assertEqual(clone["endpoint"], self.first)
        self.assertIsNotNone(self.presets.lookup(parent["id"])["sealedAt"])
        changed = self.presets.configure(clone["id"], {"endpoint": self.second, "model": "vendor/b",
                                                       "contextWindow": 32768, "maxTokens": 2048})
        self.assertEqual(changed["endpoint"], self.second)
        self.assertEqual((changed["contextWindow"], changed["maxTokens"]), (32768, 2048))

    def test_migration_keeps_existing_sealed_rows(self):
        _installed_db(self.root)
        presets = CorePresets(self.root, None, None)
        self.assertEqual(presets.lookup("a" * 32)["sealedAt"], "2026-12-01 00:00:00")
        self.assertEqual(presets.lookup("a" * 32)["sealOrigin"], "seal")
        self.assertEqual(presets.lookup("b" * 32)["sealedAt"], "2026-12-02 00:00:00")
        self.assertEqual(presets.lookup("b" * 32)["sealOrigin"], "migration")


class CardVisionTest(unittest.TestCase):
    """A card reports whether its model reads images; a route the store does not own stays
    undecided, so no warning is raised for a decision this store cannot make."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.presets = CorePresets(self.root, None, None, self.store)

    def test_endpoint_card_reports_the_store_decision(self):
        provider = self.store.configure(
            {"name": "Local", "baseUrl": "http://127.0.0.1:18081/v1", "apiKey": "sk-local",
             "models": ["qwen4-35b", "lfm3-1.7b"],
             "vision": {"lfm3-1.7b": True, "qwen4-35b": False}})["id"]
        sees = self.presets.create({"name": "Sees", "endpoint": provider, "model": "lfm3-1.7b"})
        blind = self.presets.create({"name": "Blind", "endpoint": provider, "model": "qwen4-35b"})
        unknown = self.presets.create({"name": "Unknown", "endpoint": provider, "model": "glm-4.6"})
        self.assertIs(self.presets.lookup(sees["id"])["vision"], True)
        self.assertIs(self.presets.lookup(blind["id"])["vision"], False)
        # A model the store has no value for is undecided: the card composer does not
        # warn, and the turn tries the image and learns the answer.
        self.assertIsNone(self.presets.lookup(unknown["id"])["vision"])

    def test_undecided_routes_report_no_vision_decision(self):
        cli_only = self.presets.create({"name": "CLI Only", "cli": "oh-my-pi"})
        self.assertIsNone(self.presets.lookup(cli_only["id"])["vision"])
        provider = self.store.configure(
            {"name": "Local", "baseUrl": "http://127.0.0.1:18081/v1", "apiKey": "sk-local",
             "models": ["qwen4-35b"]})["id"]
        card = self.presets.create({"name": "Removed Endpoint", "endpoint": provider, "model": "qwen4-35b"})
        self.store.remove(provider)
        self.assertIsNone(self.presets.lookup(card["id"])["vision"])

    def test_models_for_endpoint_lists_active_card_models_sorted_and_unique(self):
        provider = self.store.configure(
            {"name": "Local", "baseUrl": "http://127.0.0.1:18081/v1", "apiKey": "sk-local"})["id"]
        other = self.store.configure(
            {"name": "Other", "baseUrl": "http://127.0.0.1:18082/v1", "apiKey": "sk-other"})["id"]
        self.presets.create({"name": "B", "endpoint": provider, "model": "vendor/b"})
        self.presets.create({"name": "A", "endpoint": provider, "model": "vendor/a"})
        self.presets.create({"name": "Twice", "endpoint": provider, "model": "vendor/a"})
        self.presets.create({"name": "Elsewhere", "endpoint": other, "model": "vendor/c"})
        archived = self.presets.create({"name": "Gone", "endpoint": provider, "model": "vendor/z"})
        self.presets.archive(archived["id"])
        self.assertEqual(self.presets.models_for_endpoint(provider), ["vendor/a", "vendor/b"])
        self.assertEqual(self.presets.models_for_endpoint(other), ["vendor/c"])


if __name__ == "__main__":
    unittest.main()

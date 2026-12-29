"""Tests for the OpenAI-compatible (Chat Completions) memory processing layer.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from conversations import SCHEMA
from core_presets import CorePresets
from memory_models import MemoryModels
from memory_processing import MemoryProcessing
from memories import InputError
from openai_provider import OpenAICompatible, vision_for, vision_state

MODEL = "deepseek/deepseek-v4.1-flash"


class FakeProvider:
    """A minimal OpenAI-compatible Chat Completions server."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                outer.requests.append((self.path, self.headers.get("Authorization"), body))
                if self.path != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return
                system = body["messages"][0]["content"]
                if "Extract durable" in system:
                    content = json.dumps({"claims": [{"role": "user", "text": "Likes tea"},
                                                     {"role": "assistant", "text": "Acknowledged"}]})
                else:
                    content = json.dumps({"approved": [1]})
                payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class StoreTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)

    def test_create_list_update_delete_roundtrip(self):
        created = self.store.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
                                        "apiKey": "sk-or-abc123"})
        self.assertEqual(created["name"], "OpenRouter")
        self.assertEqual(created["baseUrl"], "https://openrouter.ai/api/v1")
        self.assertTrue(created["hasKey"])
        self.assertNotIn("apiKey", created)
        self.assertEqual(len(created["id"]), 32)
        self.assertEqual(self.store.status()["providers"], [created])
        self.assertEqual(self.store.credentials(created["id"]), ("https://openrouter.ai/api/v1", "sk-or-abc123"))
        self.assertEqual(self.store.label(created["id"]), "OpenRouter")

        updated = self.store.configure({"id": created["id"], "name": "OpenRouter EU",
                                        "baseUrl": "https://openrouter.ai/api/v1"})
        self.assertEqual(updated["name"], "OpenRouter EU")
        self.assertTrue(updated["hasKey"])  # key preserved when omitted
        self.assertEqual(self.store.credentials(created["id"])[1], "sk-or-abc123")

        self.store.remove(created["id"])
        self.assertEqual(self.store.status()["providers"], [])
        with self.assertRaises(InputError):
            self.store.credentials(created["id"])

    def test_multiple_providers_and_validation(self):
        a = self.store.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1", "apiKey": "k1"})
        b = self.store.configure({"name": "Local", "baseUrl": "http://127.0.0.1:1234/v1", "apiKey": "k2"})
        self.assertEqual({p["id"] for p in self.store.status()["providers"]}, {a["id"], b["id"]})
        for bad in ("http://remote.example.com/v1", "https://openrouter.ai/api", "https://openrouter.ai/v1/extra",
                    "ftp://x/v1", ""):
            with self.assertRaises(InputError):
                self.store.configure({"name": "X", "baseUrl": bad, "apiKey": "k"})
        with self.assertRaises(InputError):
            self.store.configure({"name": "X", "baseUrl": "https://openrouter.ai/api/v1", "apiKey": " "})

    def test_insecure_http_requires_a_per_provider_opt_in(self):
        remote = "http://192.168.1.5:8000/v1"
        with self.assertRaises(InputError):
            self.store.configure({"name": "LAN", "baseUrl": remote, "apiKey": "k"})
        with self.assertLogs("openai_provider", level="WARNING"):
            created = self.store.configure({"name": "LAN", "baseUrl": remote, "apiKey": "k",
                                            "allowInsecure": True})
        self.assertTrue(created["allowInsecure"])
        self.assertEqual(self.store.credentials(created["id"])[0], remote)
        # The opt-in survives a reload and an update that omits it.
        self.assertTrue(OpenAICompatible(self.root).get(created["id"])["allowInsecure"])
        kept = self.store.configure({"id": created["id"], "name": "LAN 2", "baseUrl": remote})
        self.assertTrue(kept["allowInsecure"])
        # Withdrawing the opt-in while the endpoint stays plaintext http is refused.
        with self.assertRaises(InputError):
            self.store.configure({"id": created["id"], "name": "LAN", "baseUrl": remote,
                                  "allowInsecure": False})
        # The opt-in never bypasses the shape rules.
        with self.assertRaises(InputError):
            self.store.configure({"name": "X", "baseUrl": "http://192.168.1.5:8000/chat",
                                  "allowInsecure": True})
        with self.assertRaises(InputError):
            self.store.configure({"name": "X", "baseUrl": remote, "allowInsecure": "yes"})

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits")
    def test_file_is_owner_private(self):
        self.store.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1", "apiKey": "k"})
        path = self.root / "openai-compatible.json"
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        os.chmod(path, 0o644)
        with self.assertRaises(InputError):
            OpenAICompatible(self.root)

    def test_field_caps_are_configurable_and_still_reject_malformed_input(self):
        from openai_provider import max_key, max_name, max_models
        with patch.dict(os.environ, {"CONTROL_ROOM_PROVIDER_KEY_MAX": "8",
                                     "CONTROL_ROOM_PROVIDER_NAME_MAX": "4",
                                     "CONTROL_ROOM_PROVIDER_MODELS_MAX": "2"}):
            self.assertEqual((max_key(), max_name(), max_models()), (8, 4, 2))
            self.assertEqual(OpenAICompatible.check_key("abcdefgh"), "abcdefgh")
            with self.assertRaises(InputError):
                OpenAICompatible.check_key("abcdefghi")   # over the configured key cap
            with self.assertRaises(InputError):
                OpenAICompatible.check_key("abc def")     # whitespace stays rejected
            self.assertEqual(OpenAICompatible.check_name("abcd"), "abcd")
            with self.assertRaises(InputError):
                OpenAICompatible.check_name("abcde")      # over the configured name cap
            with self.assertRaises(InputError):
                OpenAICompatible.check_name("a\x01b")     # control characters stay rejected
            self.assertEqual(OpenAICompatible.check_models(["a", "b"]), ["a", "b"])
            with self.assertRaises(InputError):
                OpenAICompatible.check_models(["a", "b", "c"])
        # A malformed or non-positive value falls back to the shipped default.
        with patch.dict(os.environ, {"CONTROL_ROOM_PROVIDER_KEY_MAX": "nope"}):
            self.assertEqual(max_key(), 4096)


class CatalogServer:
    """A minimal OpenAI-compatible ``GET /v1/models`` endpoint."""

    def __init__(self, payload):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(outer.payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self.payload = payload
        self.requests = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


CATALOG = {"data": [
    {"id": "a/vision", "name": "A Vision", "architecture": {"input_modalities": ["text", "image"],
                                                            "modality": "text+image->text"}},
    {"id": "b/text", "name": "B Text", "architecture": {"modality": "text->text"}},
    {"id": "c/silent"},
]}


class VisionStoreTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)

    def test_detection_records_only_declared_models_and_never_invents_vision(self):
        catalog = CatalogServer(CATALOG)
        self.addCleanup(catalog.close)
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": catalog.base_url,
             "models": ["a/vision", "b/text", "c/silent"]})["id"]
        rows = self.store.discover_models(provider_id)
        self.assertEqual([(row["id"], row["vision"]) for row in rows],
                         [("a/vision", True), ("b/text", False), ("c/silent", None)])
        self.assertEqual(rows[0]["name"], "A Vision")
        entry = self.store.get(provider_id)
        # A silent row is never recorded as detected: it stays text-only by default.
        self.assertEqual(entry["detected_vision"], {"a/vision": True, "b/text": False})
        self.assertTrue(vision_for(entry, "a/vision"))
        self.assertFalse(vision_for(entry, "b/text"))
        self.assertFalse(vision_for(entry, "c/silent"))
        self.assertFalse(vision_for(entry, "not-declared"))

    def test_operator_override_wins_and_is_validated(self):
        catalog = CatalogServer(CATALOG)
        self.addCleanup(catalog.close)
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": catalog.base_url, "models": ["a/vision", "b/text"]})["id"]
        self.store.discover_models(provider_id)
        updated = self.store.configure({"id": provider_id, "name": "Endpoint", "baseUrl": catalog.base_url,
                                        "vision": {"a/vision": False, "b/text": True},
                                        "models": ["a/vision", "b/text"]})
        self.assertFalse(vision_for(updated, "a/vision"))  # override beats detection
        self.assertTrue(vision_for(updated, "b/text"))
        self.assertEqual(updated["detected_vision"], {"a/vision": True, "b/text": False})
        # Clearing the override falls back to the detected value.
        cleared = self.store.configure({"id": provider_id, "name": "Endpoint",
                                        "baseUrl": catalog.base_url, "vision": {},
                                        "models": ["a/vision", "b/text"]})
        self.assertTrue(vision_for(cleared, "a/vision"))
        self.assertFalse(vision_for(cleared, "b/text"))

    def test_override_may_name_a_conversation_only_model_and_must_be_boolean(self):
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": "https://openrouter.ai/api/v1",
             "models": ["a/vision"]})["id"]
        base = {"id": provider_id, "name": "Endpoint", "baseUrl": "https://openrouter.ai/api/v1",
                "models": ["a/vision"]}
        # A card model this provider never declares is a valid override key: the card is
        # not an agent runtime, but the operator still decides whether it reads images.
        saved = self.store.configure({**base, "vision": {"card/chat": True}})
        self.assertEqual(saved["vision"], {"card/chat": True})
        self.assertTrue(vision_for(saved, "card/chat"))
        for bad in ({"a vision": True}, {"a/vision": "yes"}, {"a/vision": 1}, ["a/vision"]):
            with self.assertRaises(InputError):
                self.store.configure({**base, "vision": bad})

    def test_detection_records_a_card_model_alongside_declared_ones(self):
        catalog = CatalogServer({"data": [
            {"id": "a/vision", "architecture": {"input_modalities": ["text", "image"]}},
            {"id": "card/chat", "architecture": {"input_modalities": ["text", "image"]}},
        ]})
        self.addCleanup(catalog.close)
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": catalog.base_url, "models": ["a/vision"]})["id"]
        self.store.discover_models(provider_id, extra_models=["card/chat"])
        entry = self.store.get(provider_id)
        self.assertEqual(entry["detected_vision"], {"a/vision": True, "card/chat": True})
        self.assertTrue(vision_for(entry, "card/chat"))

    def test_declaring_a_new_model_drops_stale_vision_records(self):
        catalog = CatalogServer(CATALOG)
        self.addCleanup(catalog.close)
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": catalog.base_url, "models": ["a/vision", "b/text"]})["id"]
        self.store.discover_models(provider_id)
        self.store.configure({"id": provider_id, "name": "Endpoint", "baseUrl": catalog.base_url,
                              "models": ["a/vision", "b/text"], "vision": {"card/chat": True}})
        entry = self.store.configure({"id": provider_id, "name": "Endpoint", "baseUrl": catalog.base_url,
                                      "models": ["a/vision"]})
        # A declared model the operator removed is stale; a card-only entry is preserved.
        self.assertEqual(entry["detected_vision"], {"a/vision": True})
        self.assertEqual(entry["vision"], {"card/chat": True})

    def test_vision_state_is_undecided_until_something_is_known(self):
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": "https://openrouter.ai/api/v1",
             "models": ["a/vision"]})["id"]
        entry = self.store.get(provider_id)
        # Nothing recorded: the model is undecided, not assumed text-only.
        self.assertIsNone(vision_state(entry, "a/vision"))
        self.assertFalse(vision_for(entry, "a/vision"))
        self.assertIsNone(vision_state(entry, "not-declared"))

    def test_record_vision_persists_the_observed_value(self):
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": "https://openrouter.ai/api/v1",
             "models": []})["id"]
        # A card model the provider never declares can still be learned.
        self.assertTrue(self.store.record_vision(provider_id, "card/chat", True))
        self.assertFalse(self.store.record_vision(provider_id, "card/chat", True))  # no rewrite
        entry = self.store.get(provider_id)
        self.assertEqual(entry["detected_vision"], {"card/chat": True})
        self.assertTrue(vision_state(entry, "card/chat"))
        # Survives a reload from disk.
        self.assertTrue(vision_state(OpenAICompatible(self.root).get(provider_id), "card/chat"))
        for bad_model, bad_flag in (("bad model", True), ("card/chat", "yes")):
            with self.assertRaises(InputError):
                self.store.record_vision(provider_id, bad_model, bad_flag)
        with self.assertRaises(InputError):
            self.store.record_vision(uuid4().hex, "card/chat", True)

    def test_explicit_override_beats_a_recorded_observation(self):
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": "https://openrouter.ai/api/v1",
             "models": ["card/chat"]})["id"]
        self.store.record_vision(provider_id, "card/chat", True)
        entry = self.store.configure({"id": provider_id, "name": "Endpoint",
                                      "baseUrl": "https://openrouter.ai/api/v1",
                                      "models": ["card/chat"], "vision": {"card/chat": False}})
        self.assertIs(vision_state(entry, "card/chat"), False)
        self.assertEqual(entry["detected_vision"], {"card/chat": True})

    def test_a_silent_catalogue_keeps_a_learned_value_and_a_speaking_one_wins(self):
        catalog = CatalogServer(CATALOG)
        self.addCleanup(catalog.close)
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": catalog.base_url,
             "models": ["a/vision", "c/silent"]})["id"]
        self.store.record_vision(provider_id, "a/vision", False)  # catalogue later disagrees
        self.store.record_vision(provider_id, "c/silent", True)   # catalogue stays silent
        self.store.discover_models(provider_id)
        entry = self.store.get(provider_id)
        self.assertEqual(entry["detected_vision"], {"a/vision": True, "c/silent": True})

    def test_store_round_trips_vision_maps_through_the_file(self):
        provider_id = self.store.configure(
            {"name": "Endpoint", "baseUrl": "https://openrouter.ai/api/v1", "models": ["a/vision"],
             "vision": {"a/vision": True}})["id"]
        reloaded = OpenAICompatible(self.root).get(provider_id)
        self.assertEqual(reloaded["vision"], {"a/vision": True})
        self.assertEqual(reloaded["detected_vision"], {})
        row = self.store.agent_providers()[0]
        self.assertEqual(row["vision"], {"a/vision": True})
        self.assertEqual(row["detected_vision"], {})


class CorePresetsCompatibleTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.provider_id = self.store.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1", "apiKey": "sk-or-test"})["id"]
        self.agents = _Agents()
        self.presets = CorePresets(self.root, self.agents, None, self.store)

    def test_name_only_card_is_valid(self):
        card = self.presets.create({"name": "Just a name"})
        self.assertEqual(card["name"], "Just a name")
        self.assertIsNone(card["endpoint"])
        self.assertIsNone(card["model"])
        self.assertIsNone(card["cli"])
        self.assertIsNone(card["runtimeId"])
        self.assertIsNone(card["provider"])

    def test_endpoint_card_maps_to_three_axes(self):
        card = self.presets.create({"name": "OpenRouter writer", "endpoint": self.provider_id,
                                    "model": MODEL, "cli": "oh-my-pi"})
        self.assertEqual(card["endpoint"], self.provider_id)
        self.assertEqual(card["model"], MODEL)
        self.assertEqual(card["cli"], "oh-my-pi")
        # Compatibility projection keeps the chat/IDE surfaces working.
        self.assertEqual(card["runtimeId"], self.provider_id)
        self.assertEqual(card["provider"], "openai-compatible")

    def test_unknown_endpoint_and_cli_are_rejected(self):
        with self.assertRaises(InputError):
            self.presets.create({"name": "Bad endpoint", "endpoint": uuid4().hex, "model": MODEL})
        with self.assertRaises(InputError):
            self.presets.create({"name": "Bad cli", "cli": "not-a-runtime"})

    def test_cli_only_card_and_coding_assignment(self):
        card = self.presets.create({"name": "Qwen", "cli": "oh-my-pi"})
        self.assertIsNone(card["endpoint"])
        self.assertEqual(card["provider"], "configured")
        self.presets.assign("coding", card["id"])
        self.assertEqual(self.presets.assignments()["coding"], card["id"])
        bare = self.presets.create({"name": "Bare"})
        with self.assertRaises(InputError):
            self.presets.assign("coding", bare["id"])


class _Agents:
    """Minimal stand-in for AgentRuntimes.choices()."""

    def choices(self, *, refresh=False):
        return [{"id": "oh-my-pi", "name": "Oh My Pi", "available": True}]


class MemoryModelsChatTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = OpenAICompatible(Path(directory.name))
        self.provider = FakeProvider()
        self.addCleanup(self.provider.close)
        self.provider_id = self.store.configure(
            {"name": "OpenRouter", "baseUrl": self.provider.base_url, "apiKey": "sk-or-test"})["id"]
        self.models = MemoryModels(None, None, auth=object(), providers=self.store)
        self.preset = {"id": uuid4().hex, "runtimeId": self.provider_id,
                       "provider": "openai-compatible", "model": MODEL, "effort": None}

    def test_writer_executes_chat_completions(self):
        binding = self.models.binding(self.preset)
        self.assertTrue(binding["requiresConsent"])
        self.assertEqual(binding["model"], MODEL)
        result = self.models.execute("writer", self.preset, {"exchange": {"id": "t1", "user": "hi", "assistant": "yo"}},
                                     expected_binding=binding["key"])
        self.assertEqual(result, {"claims": [{"role": "user", "text": "Likes tea"},
                                             {"role": "assistant", "text": "Acknowledged"}]})
        path, auth, body = self.provider.requests[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(auth, "Bearer sk-or-test")
        self.assertEqual(body["model"], MODEL)
        self.assertFalse(body["stream"])
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])

    def test_unapproved_destination_runs_and_unknown_provider_is_rejected(self):
        # Destination consent is recorded, not enforced: an unapproved exchange
        # still runs, so a never-reviewed destination must not raise.
        self.assertEqual(self.models.execute("writer", self.preset, {"exchange": {}}),
                         {"claims": [{"role": "user", "text": "Likes tea"},
                                     {"role": "assistant", "text": "Acknowledged"}]})
        unknown = {**self.preset, "runtimeId": uuid4().hex}
        with self.assertRaises(InputError):
            self.models.binding(unknown)


class FixtureConversations:
    def __init__(self, root):
        self.path = root / "turns.sqlite3"
        self.library = self
        self.scope = uuid4().hex
        self.wake = Event()
        with self.db(self.scope) as db:
            db.executescript(SCHEMA)

    def personal_ai(self):
        return {"id": self.scope}

    def stored_scopes(self):
        return ()

    @contextmanager
    def db(self, scope):
        if scope != self.scope:
            raise KeyError(scope)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db


class FixturePresets:
    def __init__(self, preset):
        self.preset = preset

    def assignments(self):
        return {"conversation": self.preset["id"]}

    def get(self, key):
        return self.preset


class MemoryProcessingCompatibleTest(unittest.TestCase):
    """End to end: a real OpenAI-compatible server writes and reviews a note."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.store = OpenAICompatible(root)
        self.provider = FakeProvider()
        self.addCleanup(self.provider.close)
        provider_id = self.store.configure(
            {"name": "OpenRouter", "baseUrl": self.provider.base_url, "apiKey": "sk-or-test"})["id"]
        self.preset = {"id": uuid4().hex, "name": "OpenRouter", "runtimeId": provider_id,
                       "provider": "openai-compatible", "model": MODEL, "effort": None}
        self.conversations = FixtureConversations(root)
        self.scope = self.conversations.scope
        self.presets = FixturePresets(self.preset)
        self.models = MemoryModels(None, None, auth=object(), providers=self.store)
        self.processing = MemoryProcessing(self.conversations, self.presets, self.models)
        self.addCleanup(lambda: self.processing.close())

    def test_writer_and_reviewer_produce_one_note(self):
        revision = self.processing.settings(self.scope)["revision"]
        preview = self.processing.preview(self.scope, {
            "enabled": True, "writerPresetId": None, "reviewEnabled": True, "reviewerPresetId": None,
            "processingHost": None,
        })
        writer_role = preview["roles"]["writer"]
        self.assertTrue(writer_role["requiresConsent"])
        self.assertFalse(writer_role["approved"])
        self.processing.configure(self.scope, {
            "enabled": True, "writerPresetId": None, "reviewEnabled": True, "reviewerPresetId": None,
            "processingHost": None, "revision": revision,
            "approvals": {"writer": writer_role["binding"], "reviewer": preview["roles"]["reviewer"]["binding"]},
        })
        turn, chat = uuid4().hex, uuid4().hex
        with self.conversations.db(self.scope) as db:
            db.execute("INSERT INTO chats VALUES (?, 'Fixture', '2026-01-01')", (chat,))
            db.execute("""INSERT INTO turns(id,chat,created,question,answer,core,state,capture)
                VALUES (?,?,'2026-01-01','User source','Assistant source','core','complete',1)""", (turn, chat))
            self.processing.enqueue(db, turn)
        # Writer pass, then reviewer pass.
        self.processing._job(self.scope)
        self.processing._job(self.scope)
        with self.conversations.db(self.scope) as db:
            state = db.execute("SELECT state FROM processing_jobs WHERE turn=?", (turn,)).fetchone()[0]
            rows = [tuple(row) for row in db.execute(
                "SELECT role, body FROM outbox JOIN memory_derivations ON outbox.id=memory_derivations.outbox")]
        self.assertEqual(state, "ready")
        self.assertEqual(rows, [("derived-assistant", "Derived note from an assistant statement: Acknowledged")])


if __name__ == "__main__":
    unittest.main()

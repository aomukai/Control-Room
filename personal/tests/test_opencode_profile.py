"""The OpenCode provider profile a card's endpoint is launched with."""

import json
import tempfile
import unittest
from pathlib import Path

import opencode_profile

CARD = {"model": "gpt-oss-20b", "contextWindow": 131072, "maxTokens": 4096, "vision": True}
ENTRY = {"id": "acme", "name": "Acme", "baseUrl": "https://acme.example/v1"}
SECRET = "sk-live-abc123"


class OpenCodeProfileTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def profile(self, card=None, entry=None, key=SECRET):
        settings, env = opencode_profile.profile(card or CARD, entry or ENTRY, key,
                                                 self.directory.name)
        self.assertEqual(list(settings), [opencode_profile.TARGET])
        path = Path(settings[opencode_profile.TARGET])
        self.assertEqual(path.parent, Path(self.directory.name))
        return json.loads(path.read_text(encoding="utf-8")), env, path

    def test_the_profile_declares_one_provider_for_the_card_model(self):
        data, _, _ = self.profile()
        self.assertEqual(data["model"], ENTRY["id"] + "/" + CARD["model"])
        self.assertEqual(list(data["provider"]), [ENTRY["id"]])
        provider = data["provider"][ENTRY["id"]]
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["name"], "Acme")
        self.assertEqual(provider["options"]["baseURL"], ENTRY["baseUrl"])
        self.assertEqual(list(provider["models"]), [CARD["model"]])
        model = provider["models"][CARD["model"]]
        self.assertEqual(model["name"], CARD["model"])
        self.assertEqual(model["limit"], {"context": 131072, "output": 4096})
        self.assertTrue(model["attachment"])
        self.assertEqual(model["modalities"]["input"], ["text", "image"])

    def test_a_nameless_endpoint_falls_back_to_its_id(self):
        data, _, _ = self.profile(entry={"id": "acme", "baseUrl": ENTRY["baseUrl"]})
        self.assertEqual(data["provider"]["acme"]["name"], "acme")

    def test_a_plain_card_declares_no_unrequested_model_metadata(self):
        data, _, _ = self.profile(card={"model": "plain-model"})
        self.assertEqual(data["provider"][ENTRY["id"]]["models"]["plain-model"],
                         {"name": "plain-model"})

    def test_the_bearer_is_an_environment_reference(self):
        data, env, path = self.profile()
        self.assertEqual(data["provider"][ENTRY["id"]]["options"]["apiKey"],
                         "{env:CONTROL_ROOM_OPENCODE_KEY}")
        self.assertEqual(env["CONTROL_ROOM_OPENCODE_KEY"], SECRET)
        self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))
        self.assertEqual(env["OPENCODE_DISABLE_AUTOUPDATE"], "1")
        self.assertEqual(env["OPENCODE_DISABLE_MODELS_FETCH"], "1")

    def test_a_keyless_endpoint_omits_the_bearer(self):
        data, env, path = self.profile(key=None)
        self.assertNotIn("apiKey", data["provider"][ENTRY["id"]]["options"])
        self.assertNotIn("CONTROL_ROOM_OPENCODE_KEY", env)
        self.assertNotIn(SECRET, path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

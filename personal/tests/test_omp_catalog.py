"""Tests for exposing configured OpenAI-compatible providers as Oh My Pi agent runtimes.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from omp_catalog import KEY_ENV, OmpCatalog
from openai_provider import OpenAICompatible

MODEL = "deepseek/deepseek-v4.1-flash"


class ConfiguredAgentRuntimeTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tmp = Path(directory.name) / "profiles"
        self.tmp.mkdir()
        self.providers = OpenAICompatible(self.root)

    def test_models_roundtrip_and_agent_providers(self):
        created = self.providers.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
             "apiKey": "sk-or-secret", "models": [MODEL, MODEL, "z-ai/glm-4.6"]})
        self.assertEqual(created["models"], [MODEL, "z-ai/glm-4.6"])  # de-duplicated
        self.assertNotIn("apiKey", created)
        rows = self.providers.agent_providers()
        self.assertEqual([row["id"] for row in rows], [created["id"]])
        self.assertEqual(rows[0]["models"], [MODEL, "z-ai/glm-4.6"])
        self.assertEqual(rows[0]["baseUrl"], "https://openrouter.ai/api/v1")
        self.assertEqual(self.providers.key_for(created["id"]), "sk-or-secret")

    def test_invalid_model_rejected(self):
        from memories import InputError
        with self.assertRaises(InputError):
            self.providers.configure({"name": "X", "baseUrl": "https://openrouter.ai/api/v1",
                                      "apiKey": "k", "models": ["has space"]})

    def test_unconfigured_models_are_not_agent_runtimes(self):
        self.providers.configure({"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
                                  "apiKey": "sk-or-secret"})
        self.assertEqual(self.providers.agent_providers(), [])

    def test_catalog_emits_keyed_runtime_with_secret_free_profile(self):
        provider_id = self.providers.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
             "apiKey": "sk-or-secret", "models": [MODEL]})["id"]
        catalog = OmpCatalog([], str(self.tmp), self.providers)
        rows = catalog.read()
        self.assertEqual(len(rows), 1)
        row, metadata = rows[0]
        self.assertEqual(row["command"], "omp")
        self.assertEqual(row["args"], ["acp"])
        self.assertEqual(row["modelBinding"], [f"{provider_id}/{MODEL}", "https://openrouter.ai/api/v1"])
        self.assertEqual(metadata["family"], "oh-my-pi")
        self.assertEqual(metadata["modelProvider"], "OpenRouter")
        self.assertEqual(metadata["model"], MODEL)
        self.assertEqual(metadata["endpoint"], "https://openrouter.ai/api/v1")
        self.assertFalse(metadata["recallLocal"])
        self.assertEqual(metadata["env"], {KEY_ENV: "sk-or-secret"})
        # A keyed provider references the bearer only by env-var name in the profile.
        profile = Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text()
        self.assertIn("apiKey", profile)
        self.assertIn(KEY_ENV, profile)
        self.assertNotIn("sk-or-secret", profile)
        import json
        document = json.loads(profile)
        entry = document["providers"][provider_id]
        self.assertEqual(entry["baseUrl"], "https://openrouter.ai/api/v1")
        self.assertEqual(entry["api"], "openai-completions")
        self.assertEqual(entry["models"][0]["id"], MODEL)
        config = json.loads(Path(row["settings"]["/profile/.omp/agent/config.yml"]).read_text())
        self.assertEqual(config["modelRoles"]["default"], f"{provider_id}/{MODEL}")

    def test_keyless_provider_uses_auth_none(self):
        provider_id = self.providers.configure(
            {"name": "Local", "baseUrl": "http://127.0.0.1:1234/v1", "models": [MODEL]})["id"]
        catalog = OmpCatalog([], str(self.tmp), self.providers)
        rows = catalog.read()
        self.assertEqual(len(rows), 1)
        row, metadata = rows[0]
        self.assertNotIn("env", metadata)
        import json
        entry = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())["providers"][provider_id]
        self.assertEqual(entry["auth"], "none")
        self.assertNotIn("apiKey", entry)

    def test_no_registry_yields_no_configured_rows(self):
        self.assertEqual(OmpCatalog([], str(self.tmp), None).read(), [])

    def test_deepseek_model_pins_dsml_recovery_and_omits_forced_dialect(self):
        # DeepSeek's in-band tool calls must be healed by OMP's own compat key,
        # never by forcing the "deepseek" owned tool-calling dialect (which the
        # model then narrates as text). See omp_catalog._heal_model.
        provider_id = self.providers.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
             "apiKey": "sk-or-secret", "models": [MODEL, "z-ai/glm-4.6"]})["id"]
        import json
        catalog = OmpCatalog([], str(self.tmp), self.providers)
        rows = catalog.read()
        self.assertEqual(len(rows), 2)
        by_id = {}
        for row, _metadata in rows:
            document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
            for model in document["providers"][provider_id]["models"]:
                by_id[model["id"]] = model
            config = json.loads(Path(row["settings"]["/profile/.omp/agent/config.yml"]).read_text())
            # The counterproductive forced in-band dialect must not be written.
            self.assertNotIn("tools", config)
        deepseek = by_id[MODEL]
        self.assertEqual(deepseek["compat"]["streamMarkupHealingPattern"], "dsml")
        # Base compat is preserved alongside the recovery key.
        self.assertFalse(deepseek["compat"]["supportsStore"])
        # A non-DeepSeek model keeps its compat free of the DSML grammar.
        self.assertNotIn("streamMarkupHealingPattern", by_id["z-ai/glm-4.6"]["compat"])


if __name__ == "__main__":
    unittest.main()

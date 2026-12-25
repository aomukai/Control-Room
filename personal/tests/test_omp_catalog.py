"""Tests for exposing configured OpenAI-compatible providers as Oh My Pi agent runtimes.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from omp_catalog import DEFAULT_MODEL, KEY_ENV, OmpCatalog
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
        self.assertEqual(config["task"]["maxConcurrency"], 4)
        self.assertEqual(config["task"]["maxRuntimeMs"], 30 * 60 * 1000)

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


    def test_card_limits_override_model_defaults_in_profile(self):
        provider_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        catalog = OmpCatalog([], str(self.tmp), self.providers)
        row, metadata = catalog.card_profile(provider_id, "qwen4-35b",
                                             context_window=65536, max_tokens=65536)
        document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        model = document["providers"][provider_id]["models"][0]
        self.assertEqual((model["contextWindow"], model["maxTokens"]), (65536, 65536))
        self.assertEqual(metadata["contextWindow"], 65536)
        plain, plain_metadata = catalog.card_profile(provider_id, "qwen4-35b")
        plain_model = json.loads(Path(plain["settings"]["/profile/.omp/agent/models.yml"]).read_text())[
            "providers"][provider_id]["models"][0]
        self.assertEqual(plain_model["contextWindow"], DEFAULT_MODEL["contextWindow"])
        self.assertEqual(plain_model["maxTokens"], DEFAULT_MODEL["maxTokens"])
        self.assertEqual(plain_metadata["contextWindow"], DEFAULT_MODEL["contextWindow"])

    def test_a_pinned_card_effort_lands_as_the_model_thinking_default(self):
        provider_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        catalog = OmpCatalog([], str(self.tmp), self.providers)
        row, _ = catalog.card_profile(provider_id, "qwen4-35b", effort="medium")
        model = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())[
            "providers"][provider_id]["models"][0]
        # Oh My Pi's own catalog shape: reasoning plus thinking.mode=effort, with the
        # operator's level as defaultLevel and the runtime's vocabulary as efforts.
        self.assertTrue(model["reasoning"])
        self.assertEqual(model["thinking"]["mode"], "effort")
        self.assertEqual(model["thinking"]["defaultLevel"], "medium")
        self.assertIn("minimal", model["thinking"]["efforts"])
        # Oh My Pi's schema has no "none": listing it rejects the whole models.yml.
        self.assertNotIn("none", model["thinking"]["efforts"])
        # A card with no pinned effort leaves the runtime's own default in charge.
        plain, _ = catalog.card_profile(provider_id, "qwen4-35b")
        plain_model = json.loads(Path(plain["settings"]["/profile/.omp/agent/models.yml"]).read_text())[
            "providers"][provider_id]["models"][0]
        self.assertNotIn("thinking", plain_model)
        self.assertNotIn("reasoning", plain_model)

    def test_delegation_binding_limits_override_delegate_model_defaults(self):
        main_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        sub_id = self.providers.configure(
            {"name": "Local LFM3", "baseUrl": "http://127.0.0.1:18090/v1",
             "apiKey": "sk-lfm-secret", "models": ["lfm3-1.7b"]})["id"]
        delegate_id = "d" * 32
        bindings = {"smol": {"endpoint": sub_id, "model": "lfm3-1.7b",
                             "contextWindow": 32768, "maxTokens": 1024,
                             "delegateId": delegate_id, "delegateName": "LFM3"}}
        catalog = OmpCatalog([], str(self.tmp), self.providers,
                             delegations=lambda card_id: bindings if card_id == "c" * 32 else {})
        row, metadata = catalog.card_profile(main_id, "qwen4-35b", card_id="c" * 32)
        document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        delegate = document["providers"]["card-" + delegate_id]["models"][0]
        self.assertEqual((delegate["contextWindow"], delegate["maxTokens"]), (32768, 1024))
        self.assertEqual(metadata["delegations"], bindings)

    def test_a_delegate_runs_at_its_own_card_effort_and_limits(self):
        main_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        sub_id = self.providers.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1",
             "apiKey": "sk-or", "models": ["openai/gpt-5.2"]})["id"]
        first, second = "d" * 32, "e" * 32
        bindings = {"smol": {"endpoint": sub_id, "model": "openai/gpt-5.2", "effort": "high",
                             "contextWindow": 65536, "maxTokens": 2048,
                             "delegateId": first, "delegateName": "GPT-5.2 high"},
                    "task": {"endpoint": sub_id, "model": "openai/gpt-5.2", "effort": "low",
                             "delegateId": second, "delegateName": "GPT-5.2 low"}}
        catalog = OmpCatalog([], str(self.tmp), self.providers,
                             delegations=lambda card_id: bindings if card_id == "c" * 32 else {})
        row, _ = catalog.card_profile(main_id, "qwen4-35b", card_id="c" * 32)
        config = json.loads(Path(row["settings"]["/profile/.omp/agent/config.yml"]).read_text())
        # Two delegates on one model at different efforts stay distinct by the
        # selector's :level thinking suffix, and the parent's own roles are intact.
        self.assertEqual(config["modelRoles"]["smol"], f"card-{first}/openai/gpt-5.2:high")
        self.assertEqual(config["modelRoles"]["task"], f"card-{second}/openai/gpt-5.2:low")
        self.assertEqual(config["modelRoles"]["default"], f"{main_id}/qwen4-35b")
        document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        smol = document["providers"]["card-" + first]["models"][0]
        self.assertEqual((smol["contextWindow"], smol["maxTokens"]), (65536, 2048))

    def test_delegation_bindings_add_provider_and_override_only_their_role(self):
        import json
        main_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        sub_id = self.providers.configure(
            {"name": "Local LFM3", "baseUrl": "http://127.0.0.1:18090/v1",
             "apiKey": "sk-lfm-secret", "models": ["lfm3-1.7b"]})["id"]
        delegate_id = "d" * 32
        bindings = {"smol": {"endpoint": sub_id, "model": "lfm3-1.7b",
                             "delegateId": delegate_id, "delegateName": "LFM3 1.7B・Local"}}
        delegate_provider = "card-" + delegate_id
        catalog = OmpCatalog([], str(self.tmp), self.providers,
                             delegations=lambda card_id: bindings if card_id == "c" * 32 else {})
        row, metadata = catalog.card_profile(main_id, "qwen4-35b", card_id="c" * 32)
        profile = Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text()
        document = json.loads(profile)
        config = json.loads(Path(row["settings"]["/profile/.omp/agent/config.yml"]).read_text())
        # Both providers are registered in the same profile; the delegate role is
        # bound to the delegate model under a card-keyed provider (so two cards on
        # the same endpoint stay distinguishable) while the parent keeps its roles.
        self.assertEqual(set(document["providers"]), {main_id, delegate_provider})
        self.assertEqual(document["providers"][delegate_provider]["baseUrl"], "http://127.0.0.1:18090/v1")
        self.assertEqual([m["id"] for m in document["providers"][delegate_provider]["models"]], ["lfm3-1.7b"])
        self.assertEqual(config["modelRoles"]["default"], f"{main_id}/qwen4-35b")
        self.assertEqual(config["modelRoles"]["task"], f"{main_id}/qwen4-35b")
        self.assertEqual(config["modelRoles"]["smol"], f"{delegate_provider}/lfm3-1.7b")
        self.assertEqual(metadata["delegations"], bindings)
        self.assertEqual(metadata["cardId"], "c" * 32)
        delegate_env = "OMP_DELEGATE_KEY_" + sub_id[:8]
        self.assertEqual(metadata["env"][delegate_env], "sk-lfm-secret")
        self.assertNotIn(KEY_ENV, metadata["env"])
        self.assertIn(delegate_env, profile)
        self.assertNotIn("sk-lfm-secret", profile)
        # A card without bindings keeps a single-provider profile.
        plain, plain_metadata = catalog.card_profile(main_id, "qwen4-35b", card_id="f" * 32)
        plain_document = json.loads(Path(plain["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        self.assertEqual(set(plain_document["providers"]), {main_id})
        self.assertNotIn("delegations", plain_metadata)
        plain_config = json.loads(Path(plain["settings"]["/profile/.omp/agent/config.yml"]).read_text())
        self.assertEqual(plain_config["modelRoles"]["smol"], f"{main_id}/qwen4-35b")

    def test_delegation_to_missing_provider_falls_back_to_the_parent_model(self):
        main_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        bindings = {"smol": {"endpoint": "e" * 32, "model": "lfm3-1.7b",
                             "delegateId": "d" * 32, "delegateName": "Gone"}}
        catalog = OmpCatalog([], str(self.tmp), self.providers,
                             delegations=lambda card_id: bindings)
        row, metadata = catalog.card_profile(main_id, "qwen4-35b", card_id="c" * 32)
        document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        config = json.loads(Path(row["settings"]["/profile/.omp/agent/config.yml"]).read_text())
        self.assertEqual(set(document["providers"]), {main_id})
        self.assertEqual(config["modelRoles"]["smol"], f"{main_id}/qwen4-35b")
        self.assertNotIn("delegations", metadata)


    def test_two_delegate_cards_on_one_endpoint_get_distinct_card_selectors(self):
        import json
        main_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        sub_id = self.providers.configure(
            {"name": "Local LFM3", "baseUrl": "http://127.0.0.1:19090/v1",
             "models": ["lfm3-1.7b"]})["id"]
        first, second = "a" * 32, "b" * 32
        bindings = {
            "smol": {"endpoint": sub_id, "model": "lfm3-1.7b", "delegateId": first, "delegateName": "A"},
            "task": {"endpoint": sub_id, "model": "lfm3-1.7b", "delegateId": second, "delegateName": "B"},
        }
        catalog = OmpCatalog([], str(self.tmp), self.providers,
                             delegations=lambda card_id: bindings)
        row, metadata = catalog.card_profile(main_id, "qwen4-35b", card_id="c" * 32)
        document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        config = json.loads(Path(row["settings"]["/profile/.omp/agent/config.yml"]).read_text())
        self.assertEqual(set(document["providers"]), {main_id, "card-" + first, "card-" + second})
        self.assertEqual(config["modelRoles"]["smol"], f"card-{first}/lfm3-1.7b")
        self.assertEqual(config["modelRoles"]["task"], f"card-{second}/lfm3-1.7b")
        self.assertEqual(metadata["delegations"]["smol"]["delegateId"], first)
        self.assertEqual(metadata["delegations"]["task"]["delegateId"], second)


    def test_image_input_follows_the_store_never_assumed(self):
        provider_id = self.providers.configure(
            {"name": "OpenRouter", "baseUrl": "https://openrouter.ai/api/v1", "apiKey": "sk-or-secret",
             "models": [MODEL, "z-ai/glm-4.6"], "vision": {MODEL: True}})["id"]
        catalog = OmpCatalog([], str(self.tmp), self.providers)
        rows = catalog.read()
        self.assertEqual(len(rows), 2)
        by_id = {}
        for row, metadata in rows:
            document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
            for model in document["providers"][provider_id]["models"]:
                by_id[model["id"]] = (model, metadata)
        # The overridden model gets images; an untouched model stays text-only, and the
        # runtime metadata reports the same answer so a dropped image can be announced.
        self.assertEqual(by_id[MODEL][0]["input"], ["text", "image"])
        self.assertTrue(by_id[MODEL][1]["vision"])
        self.assertEqual(by_id["z-ai/glm-4.6"][0]["input"], ["text"])
        self.assertFalse(by_id["z-ai/glm-4.6"][1]["vision"])

    def test_delegate_model_image_input_follows_its_own_provider(self):
        main_id = self.providers.configure(
            {"name": "Local Qwen", "baseUrl": "http://127.0.0.1:18081/v1",
             "models": ["qwen4-35b"]})["id"]
        sub_id = self.providers.configure(
            {"name": "Local LFM3", "baseUrl": "http://127.0.0.1:18090/v1", "apiKey": "sk-lfm-secret",
             "models": ["lfm3-1.7b"], "vision": {"lfm3-1.7b": True}})["id"]
        delegate_id = "d" * 32
        bindings = {"smol": {"endpoint": sub_id, "model": "lfm3-1.7b",
                             "delegateId": delegate_id, "delegateName": "LFM3"}}
        catalog = OmpCatalog([], str(self.tmp), self.providers,
                             delegations=lambda card_id: bindings if card_id == "c" * 32 else {})
        row, _metadata = catalog.card_profile(main_id, "qwen4-35b", card_id="c" * 32)
        document = json.loads(Path(row["settings"]["/profile/.omp/agent/models.yml"]).read_text())
        self.assertEqual(document["providers"][main_id]["models"][0]["input"], ["text"])
        self.assertEqual(document["providers"]["card-" + delegate_id]["models"][0]["input"], ["text", "image"])


if __name__ == "__main__":
    unittest.main()

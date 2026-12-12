"""Build isolated Oh My Pi profiles from the endpoints enabled for this installation.

Two kinds of provider back an Oh My Pi agent runtime:

* Credential-free providers in the home ``~/.omp/agent/models.yml`` (for example a
  local ``llama-server``). Selected explicitly with ``--omp-model provider/model``.
* Configured OpenAI-compatible providers (OpenRouter, DeepSeek, ...) held in
  Control Room's private provider store and given model IDs in Settings. Each
  declared model becomes one selectable Oh My Pi agent runtime.

Either way the generated profile is secret-free: a keyed provider references the
bearer only by the environment-variable name ``OMP_PROVIDER_KEY``, and the real
key is injected into the sandboxed process environment at launch.
"""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urlsplit

KEY_ENV = "OMP_PROVIDER_KEY"
PROFILE_FIELDS = ("baseUrl", "api", "auth")


# Oh My Pi keys its DeepSeek in-band ("DSML") recovery — the streaming markup
# healer that reconstructs a leaked `<｜DSML｜tool_calls>` envelope into a real tool
# call, plus the strip-and-nudge for a malformed envelope — off
# ``isDsmlLeakRecoveryTarget`` (pi-ai/src/utils/dsml-leak.ts). That returns true
# when the model's identity class is "deepseek" OR its compat carries
# ``streamMarkupHealingPattern: "dsml"``. Identity classification is derived from
# the model id, so a configured endpoint whose DeepSeek model id Oh My Pi does
# not recognise would silently run with recovery OFF and leak the markup as plain
# text. Pinning the compat key makes recovery independent of the bundled
# classifier. See pi-catalog/src/compat/resolve.ts:598,634.
DSML_HEALING_COMPAT = "streamMarkupHealingPattern"
DSML_HEALING_PATTERN = "dsml"


def _is_deepseek(model_id):
    """Whether a model id names a DeepSeek model whose in-band tool calls OMP must parse."""
    return isinstance(model_id, str) and "deepseek" in model_id.lower()


def _heal_model(model):
    """Add the DeepSeek in-band recovery compat to a model definition, if not already set.

    Returns the model unchanged when it is not a DeepSeek model, so DeepSeek's
    tool-call grammar is never applied to another family's prose.
    """
    if not isinstance(model, dict) or not _is_deepseek(model.get("id")):
        return model
    compat = dict(model.get("compat") or {})
    compat.setdefault(DSML_HEALING_COMPAT, DSML_HEALING_PATTERN)
    return {**model, "compat": compat}


# A conservative default for an OpenAI Chat Completions model reached over HTTPS.
DEFAULT_MODEL = {
    "input": ["text"],
    "contextWindow": 131072,
    "maxTokens": 8192,
    "compat": {"supportsStore": False, "supportsDeveloperRole": False, "maxTokensField": "max_tokens"},
}


class OmpCatalog:
    def __init__(self, selectors, temporary, providers=None):
        self.selectors = selectors
        self.temporary = temporary
        self.providers = providers
        self.profiles = {}

    def read(self):
        result = self._read_home()
        result.extend(self._read_configured())
        return result

    def _read_home(self):
        if not self.selectors:
            return []
        try:
            import yaml
        except ImportError:
            raise ValueError("The optional --omp-model integration requires PyYAML.") from None
        try:
            config = yaml.safe_load((Path.home() / ".omp/agent/models.yml").read_text())
            providers = config["providers"]
        except (OSError, KeyError, TypeError, yaml.YAMLError):
            raise ValueError("Cannot read providers from Oh My Pi models.yml.") from None
        enabled = {}
        for selector in self.selectors:
            name, _, default = selector.partition("/")
            provider = providers.get(name) if isinstance(providers, dict) else None
            if not isinstance(provider, dict) or provider.get("auth") != "none" or not default:
                raise ValueError("--omp-model needs a credential-free provider/model from Oh My Pi models.yml.")
            models = provider.get("models")
            if not isinstance(models, list) or not any(isinstance(m, dict) and m.get("id") == default for m in models):
                raise ValueError("The configured --omp-model is absent from Oh My Pi models.yml.")
            enabled[name] = provider
        result = []
        for name, provider in enabled.items():
            base = provider.get("baseUrl")
            endpoint = urlsplit(base) if isinstance(base, str) else None
            if not endpoint or endpoint.scheme not in ("http", "https") or not endpoint.hostname:
                raise ValueError("The configured Oh My Pi provider needs an HTTP or HTTPS endpoint.")
            public_url = base if not (endpoint.username is not None or endpoint.password is not None
                                      or endpoint.query or endpoint.fragment) else None
            for model in provider["models"]:
                if not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"]:
                    continue
                selector = f"{name}/{model['id']}"
                key = "omp-model-" + sha256(selector.encode()).hexdigest()[:24]
                settings = self.settings(name, provider, [model], selector)
                row = {"id": key, "name": f"Oh My Pi · {model.get('name') or model['id']}"[:64],
                       "command": "omp", "args": ["acp"], "modelBinding": [selector, base], "settings": settings}
                metadata = {"family": "oh-my-pi", "modelProvider": name, "model": model["id"], "endpoint": public_url, "contextWindow": model.get("contextWindow"),
                            "recallLocal": public_url is not None and endpoint.hostname in ("127.0.0.1", "::1", "localhost")}
                if selector == self.selectors[0]:
                    result.append(({**row, "id": "oh-my-pi"}, {**metadata, "aliasFor": key}))
                result.append((row, metadata))
        return result

    def card_profile(self, endpoint, model):
        # Workbench also accepts manually entered models outside the discovery list.
        if self.providers is None:
            raise ValueError("Choose a saved endpoint.")
        entry, key = self.providers.agent_snapshot(endpoint)
        rows = self._read_configured([{**entry, "models": [model]}], lambda _: key)
        if not rows:
            raise ValueError("Choose a valid saved Oh My Pi endpoint.")
        return rows[0]

    def _read_configured(self, entries=None, key_for=None):
        if self.providers is None:
            return []
        try:
            if entries is None:
                entries = self.providers.agent_providers()
            if key_for is None:
                key_for = self.providers.key_for
        except (AttributeError, TypeError):
            return []
        result = []
        for entry in entries:
            base = entry["baseUrl"]
            endpoint = urlsplit(base) if isinstance(base, str) else None
            if not endpoint or endpoint.scheme not in ("http", "https") or not endpoint.hostname:
                continue
            key = key_for(entry["id"]) or ""
            for model_id in entry["models"]:
                selector = f"{entry['id']}/{model_id}"
                runtime_id = "omp-model-" + sha256(selector.encode()).hexdigest()[:24]
                provider = {"baseUrl": base, "api": "openai-completions"}
                metadata = {"family": "oh-my-pi", "modelProvider": entry["name"], "model": model_id,
                            "endpoint": base, "recallLocal": False, "contextWindow": DEFAULT_MODEL["contextWindow"]}
                if key:
                    provider["apiKey"] = KEY_ENV
                    metadata["env"] = {KEY_ENV: key}
                else:
                    provider["auth"] = "none"
                model = {"id": model_id, "name": model_id, **DEFAULT_MODEL}
                settings = self.settings(entry["id"], provider, [model], selector)
                row = {"id": runtime_id, "name": f"{entry['name']} · {model_id}"[:64], "command": "omp",
                       "args": ["acp"], "modelBinding": [selector, base], "settings": settings}
                result.append((row, metadata))
        return result

    def settings(self, name, provider, models, selector):
        # An active CLI can keep reading its profile while the user refreshes the catalog.
        profile = {field: provider[field] for field in (*PROFILE_FIELDS, "apiKey") if field in provider}
        profile["models"] = [_heal_model(model) for model in models]
        serialized = json.dumps({"providers": {name: profile}})
        profile_key = (selector, serialized)
        location = self.profiles.get(profile_key)
        if location is None:
            location = Path(mkdtemp(dir=self.temporary))
            (location / "models.yml").write_text(serialized)
            roles = ("default", "smol", "slow", "plan", "commit", "task", "advisor", "tiny", "memory")
            document = {"modelRoles": dict.fromkeys(roles, selector)}
            (location / "config.yml").write_text(json.dumps(document))
            self.profiles[profile_key] = location
        return {
            f"/profile/.omp/agent/{filename}": str(location / filename)
            for filename in ("models.yml", "config.yml")
        }

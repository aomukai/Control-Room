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
import re
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urlsplit

from openai_provider import vision_for

KEY_ENV = "OMP_PROVIDER_KEY"
PROFILE_FIELDS = ("baseUrl", "api", "auth")
# OMP model roles a delegation binding may target (see core_presets.DELEGATION_ROLES).
MODEL_ROLES = ("default", "smol", "slow", "plan", "commit", "task", "advisor", "tiny", "memory")
DELEGATE_KEY_PREFIX = "OMP_DELEGATE_KEY_"
# Subagent budgets written into every generated profile. OMP releases its own
# execution slots when a task settles; a finite runtime cap and a small
# concurrency ceiling keep a stuck or runaway delegation from holding one.
TASK_MAX_CONCURRENCY = 4
TASK_MAX_RUNTIME_MS = 30 * 60 * 1000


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


# A conservative default for an OpenAI Chat Completions model reached over HTTPS. Its
# text-only ``input`` is the fallback: a model the store has not proven to read images is
# declared text-only, so OMP never sends it an image block it cannot accept.
DEFAULT_MODEL = {
    "input": ["text"],
    "contextWindow": 131072,
    "maxTokens": 8192,
    "compat": {"supportsStore": False, "supportsDeveloperRole": False, "maxTokensField": "max_tokens"},
}


def _model_input(entry, model_id):
    """The generated model's ``input`` list: images only when the store says it reads them."""
    return ["text", "image"] if vision_for(entry, model_id) else ["text"]


def _model_definition(entry, model_id, context_window=None, max_tokens=None, effort=None):
    """The generated model dict: the store's vision decision plus any explicit card limits.

    ``DEFAULT_MODEL`` supplies the fallback context window and maximum output
    tokens; a card's configured limit overrides it, and a limit of ``None`` keeps
    the default rather than writing a null the runtime would have to interpret.
    A pinned reasoning effort is written in the shape Oh My Pi's own catalog uses
    (``reasoning`` plus ``thinking.mode=effort``), so the runtime applies the level
    to this model's requests. ``efforts`` lists the levels the runtime accepts, so a
    delegated role selector may still name any of them; ``defaultLevel`` is the
    operator's choice for the card's own turns.
    """
    model = {"id": model_id, "name": model_id, **DEFAULT_MODEL, "input": _model_input(entry, model_id)}
    if context_window is not None:
        model["contextWindow"] = context_window
    if max_tokens is not None:
        model["maxTokens"] = max_tokens
    if effort:
        from reasoning_effort import OMP_LEVELS
        model["reasoning"] = True
        model["thinking"] = {"mode": "effort", "efforts": list(OMP_LEVELS), "defaultLevel": effort}
    return model


def delegate_provider_id(endpoint, delegate_id):
    """Provider key for a delegated card in the generated OMP profile.

    Keyed by the card (not just its endpoint) so two delegate cards that point
    at the same endpoint and model stay distinguishable by their model selector
    -- they can carry different memory-access consents, and the recall tool
    gates by the calling agent's selector.
    """
    if isinstance(delegate_id, str) and re.fullmatch(r"[a-f0-9]{32}", delegate_id):
        return "card-" + delegate_id
    return endpoint


class OmpCatalog:
    def __init__(self, selectors, temporary, providers=None, delegations=None):
        self.selectors = selectors
        self.temporary = temporary
        self.providers = providers
        # delegation callback: card id -> {role: {endpoint, model, delegateId, delegateName}}
        self.delegations = delegations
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
                            "vision": isinstance(model.get("input"), list) and "image" in model["input"],
                            "recallLocal": public_url is not None and endpoint.hostname in ("127.0.0.1", "::1", "localhost")}
                if selector == self.selectors[0]:
                    result.append(({**row, "id": "oh-my-pi"}, {**metadata, "aliasFor": key}))
                result.append((row, metadata))
        return result

    def card_profile(self, endpoint, model, card_id=None, context_window=None, max_tokens=None, effort=None):
        # Workbench also accepts manually entered models outside the discovery list.
        if self.providers is None:
            raise ValueError("Choose a saved endpoint.")
        entry, key = self.providers.agent_snapshot(endpoint)
        rows = self._read_configured([{**entry, "models": [model]}], lambda _: key, card_id=card_id,
                                     context_window=context_window, max_tokens=max_tokens, effort=effort)
        if not rows:
            raise ValueError("Choose a valid saved Oh My Pi endpoint.")
        return rows[0]

    def _delegation_specs(self, card_id):
        """Resolve one card's role->delegate bindings into profile providers + env.

        Returns (specs, env, applied) where specs maps an OMP model role to the
        delegate provider/model it is bound to, env carries every delegate
        bearer by environment-variable name (never a key in a profile file), and
        applied is the subset of bindings that actually took effect.
        """
        if not self.delegations or not card_id or self.providers is None:
            return {}, {}, {}
        try:
            bindings = self.delegations(card_id) or {}
        except (AttributeError, TypeError, ValueError):
            return {}, {}, {}
        specs, env, applied = {}, {}, {}
        for role, binding in sorted(bindings.items()):
            if role not in MODEL_ROLES or not isinstance(binding, dict):
                continue
            endpoint, model = binding.get("endpoint"), binding.get("model")
            if not isinstance(endpoint, str) or not isinstance(model, str) or not model:
                continue
            try:
                entry = self.providers.get(endpoint)
                base = entry.get("baseUrl")
                key = self.providers.key_for(endpoint) or ""
            except Exception:  # noqa: BLE001 - a missing provider stays unbound
                continue
            if not isinstance(base, str) or urlsplit(base).scheme not in ("http", "https"):
                continue
            provider_id = delegate_provider_id(endpoint, binding.get("delegateId"))
            spec = {"providerId": provider_id, "baseUrl": base, "model": model,
                    "effort": binding.get("effort"),
                    "modelDict": _model_definition(entry, model, binding.get("contextWindow"),
                                                   binding.get("maxTokens"))}
            if key:
                env_name = DELEGATE_KEY_PREFIX + endpoint[:8]
                spec["envKey"] = env_name
                env[env_name] = key
            specs[role] = spec
            applied[role] = dict(binding)
        return specs, env, applied

    def _read_configured(self, entries=None, key_for=None, card_id=None,
                         context_window=None, max_tokens=None, effort=None):
        if self.providers is None:
            return []
        try:
            if entries is None:
                entries = self.providers.agent_providers()
            if key_for is None:
                key_for = self.providers.key_for
        except (AttributeError, TypeError):
            return []
        delegates, delegate_env, delegate_bindings = self._delegation_specs(card_id)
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
                            "endpoint": base, "recallLocal": False,
                            "contextWindow": (context_window if context_window is not None
                                              else DEFAULT_MODEL["contextWindow"]),
                            "vision": vision_for(entry, model_id)}
                if card_id:
                    metadata["cardId"] = card_id
                if delegate_bindings:
                    metadata["delegations"] = delegate_bindings
                env = dict(delegate_env)
                if key:
                    provider["apiKey"] = KEY_ENV
                    env[KEY_ENV] = key
                else:
                    provider["auth"] = "none"
                if env:
                    metadata["env"] = env
                model = _model_definition(entry, model_id, context_window, max_tokens, effort)
                settings = self.settings(entry["id"], provider, [model], selector, delegates=delegates)
                row = {"id": runtime_id, "name": f"{entry['name']} · {model_id}"[:64], "command": "omp",
                       "args": ["acp"], "modelBinding": [selector, base], "settings": settings}
                result.append((row, metadata))
        return result

    def settings(self, name, provider, models, selector, *, delegates=None):
        # An active CLI can keep reading its profile while the user refreshes the catalog.
        profile = {field: provider[field] for field in (*PROFILE_FIELDS, "apiKey") if field in provider}
        profile["models"] = [_heal_model(model) for model in models]
        providers = {name: profile}
        roles = dict.fromkeys(MODEL_ROLES, selector)
        for role, spec in sorted((delegates or {}).items()):
            # A delegate runs at its own card's reasoning effort: Oh My Pi reads a
            # role selector's ``:level`` thinking suffix, so the delegate's effort
            # is enforced upstream on the subagent request rather than merely
            # recorded here. An unset effort writes no suffix, leaving the level
            # to the runtime default.
            selector_for_role = f"{spec['providerId']}/{spec['model']}"
            if spec.get("effort"):
                selector_for_role += ":" + spec["effort"]
            roles[role] = selector_for_role
            pid = spec["providerId"]
            if pid == name:
                if not any(model.get("id") == spec["model"] for model in profile["models"]):
                    profile["models"].append(_heal_model(dict(spec["modelDict"])))
            elif pid not in providers:
                entry = {"baseUrl": spec["baseUrl"], "api": "openai-completions",
                         "models": [_heal_model(dict(spec["modelDict"]))]}
                if spec.get("envKey"):
                    entry["apiKey"] = spec["envKey"]
                else:
                    entry["auth"] = "none"
                providers[pid] = entry
        serialized = json.dumps({"providers": providers}, sort_keys=True)
        document = {"modelRoles": roles,
                    "task": {"maxConcurrency": TASK_MAX_CONCURRENCY,
                             "maxRuntimeMs": TASK_MAX_RUNTIME_MS}}
        profile_key = (selector, serialized, json.dumps(document, sort_keys=True))
        location = self.profiles.get(profile_key)
        if location is None:
            location = Path(mkdtemp(dir=self.temporary))
            (location / "models.yml").write_text(serialized)
            (location / "config.yml").write_text(json.dumps(document))
            self.profiles[profile_key] = location
        return {
            f"/profile/.omp/agent/{filename}": str(location / filename)
            for filename in ("models.yml", "config.yml")
        }

"""Operator-set OpenAI-compatible (Chat Completions) providers.

Each provider is a named base URL plus bearer key. The endpoints and their keys are
operator secrets and live here, outside the core presets (which stay endpoint- and
secret-free). A preset only names the provider (as its runtime ID) and the model; the
base URL and key are resolved from this store at processing time. Multiple providers can
be configured, so one OpenRouter endpoint, one local LM Studio server, and so on can all
be available at once.

A provider may also declare ``models`` (OpenAI Chat Completions model IDs). Each declared
model then becomes a selectable Oh My Pi **agent runtime** (see ``omp_catalog.py``): the
runtime is launched against the provider's base URL, and the stored key is injected into
the sandboxed process environment under ``OMP_PROVIDER_KEY`` (never written to a profile
file). A provider without ``models`` is used only for memory processing.

Whether a model reads images is recorded per model: ``vision`` holds the operator's
explicit override from Settings, ``detected_vision`` the last value learned about the
model — read from the endpoint's own catalogue, or observed on a real turn (see
``record_vision``). Both maps may name a conversation-only model that a core card
uses but that this provider does not declare, so the operator can set image support for
it too. ``vision_state`` resolves the two to True, False, or None when nothing is known
yet, so a caller can send an image optimistically and learn from the outcome;
``vision_for`` collapses that to a boolean for callers that must decide up front (see
``omp_catalog.py``).
"""

import json
import logging
import os
import sys
from pathlib import Path
import re
import secrets
import stat
from tempfile import mkstemp
from threading import RLock
from urllib.parse import urlsplit

from memories import InputError

MAX_FILE = 256_000
MAX_KEY = 4096
MAX_KEY_ENV = "CONTROL_ROOM_PROVIDER_KEY_MAX"
MAX_NAME = 120
MAX_NAME_ENV = "CONTROL_ROOM_PROVIDER_NAME_MAX"
MAX_PROVIDERS = 32
MAX_MODELS = 64
MAX_MODELS_ENV = "CONTROL_ROOM_PROVIDER_MODELS_MAX"
ID = re.compile(r"[a-f0-9]{32}")


def _cap(env, default):
    """A positive integer cap from ``env``, else ``default``. Malformed values fall back."""
    try:
        value = int(os.environ.get(env, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def max_key():
    """The provider key byte cap: ``CONTROL_ROOM_PROVIDER_KEY_MAX`` or the default."""
    return _cap(MAX_KEY_ENV, MAX_KEY)


def max_name():
    """The provider name byte cap: ``CONTROL_ROOM_PROVIDER_NAME_MAX`` or the default."""
    return _cap(MAX_NAME_ENV, MAX_NAME)


def max_models():
    """The per-provider model-count cap: ``CONTROL_ROOM_PROVIDER_MODELS_MAX`` or the default."""
    return _cap(MAX_MODELS_ENV, MAX_MODELS)


MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
LOOPBACK = ("localhost", "127.0.0.1", "::1")
# Per-provider entry keys: the operator's vision override, the catalogue-detected one,
# and the operator's opt-in to a plaintext http endpoint.
ENTRY_FIELDS = ("name", "base_url", "api_key", "models", "vision", "detected_vision", "allow_insecure")

logger = logging.getLogger(__name__)


def vision_state(entry, model_id):
    """Whether a model reads images: True, False, or None when nothing is known.

    The operator's explicit override wins; otherwise the last learned value (catalogue
    or observed on a turn). An unlisted or unknown model is undecided (None) rather than
    assumed text-only, so a caller may send an image optimistically and learn from the
    endpoint's answer instead of withholding it behind a manual Settings override.
    """
    if not isinstance(entry, dict) or not isinstance(model_id, str):
        return None
    override = (entry.get("vision") or {}).get(model_id)
    if isinstance(override, bool):
        return override
    detected = (entry.get("detected_vision") or {}).get(model_id)
    return detected if isinstance(detected, bool) else None


def vision_for(entry, model_id):
    """Whether a declared model reads images, as a boolean for up-front decisions.

    True only when ``vision_state`` is True; a model that is undecided or known to be
    text-only reports False. Callers that can defer the decision and learn from a real
    request should use ``vision_state`` instead.
    """
    return vision_state(entry, model_id) is True


def _valid_vision_map(value):
    if not isinstance(value, dict) or len(value) > max_models():
        return False
    return all(isinstance(key, str) and MODEL.fullmatch(key) is not None and isinstance(flag, bool)
               for key, flag in value.items())


def _row_vision(row):
    """Image support from one catalogue row, or None when the row does not say.

    OpenRouter reports ``architecture.input_modalities`` / ``architecture.modality``;
    some OpenAI-compatible servers report a top-level ``input_modalities`` / ``modality``.
    """
    architecture = row.get("architecture")
    modalities = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    modalities = row.get("input_modalities", modalities)
    if isinstance(modalities, list):
        return "image" in modalities
    modality = row.get("modality") or (architecture.get("modality") if isinstance(architecture, dict) else None)
    if isinstance(modality, str):
        return "image" in modality
    return None


class OpenAICompatible:
    """A registry of operator-configured OpenAI-compatible Chat Completions endpoints."""

    def __init__(self, data_root):
        self.path = Path(data_root) / "openai-compatible.json"
        self._lock = RLock()
        self._data = self._load()

    def _load(self):
        windows = sys.platform == "win32"
        try:
            if windows:
                if stat.S_ISLNK(os.lstat(self.path).st_mode):
                    raise ValueError("The provider file is not private.")
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self.path, flags), "rb") as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (not windows and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
                    raise ValueError("The provider file is not private.")
                raw = file.read(MAX_FILE + 1)
                if len(raw) > MAX_FILE:
                    raise ValueError("The provider file is too large.")
                result = json.loads(raw)
                if not self._valid_document(result):
                    raise ValueError("Unsupported provider file.")
                return result
        except FileNotFoundError:
            return {"version": 2, "providers": {}}
        except (OSError, ValueError, RecursionError):
            raise InputError("Could not read the OpenAI-compatible provider file.") from None

    @staticmethod
    def _valid_document(document):
        if not isinstance(document, dict) or document.get("version") != 2:
            return False
        providers = document.get("providers")
        if not isinstance(providers, dict) or len(providers) > MAX_PROVIDERS:
            return False
        for provider_id, entry in providers.items():
            if not isinstance(provider_id, str) or ID.fullmatch(provider_id) is None:
                return False
            if not isinstance(entry, dict) or set(entry) - set(ENTRY_FIELDS):
                return False
            if not all(isinstance(entry.get(field), str) for field in ("name", "base_url", "api_key")):
                return False
            if not isinstance(entry.get("allow_insecure", False), bool):
                return False
            models = entry.get("models", [])
            if (not isinstance(models, list) or len(models) > max_models()
                    or not all(isinstance(model, str) and MODEL.fullmatch(model) for model in models)):
                return False
            # Vision maps may name a chat-only card model as well as a declared
            # agent-runtime model; declaring a model is what creates the runtime.
            if not _valid_vision_map(entry.get("vision", {})):
                return False
            if not _valid_vision_map(entry.get("detected_vision", {})):
                return False
        return True

    def _save(self, data):
        file_path = None
        with self._lock:
            try:
                fd, file_path = mkstemp(prefix=".openai-compatible-", dir=self.path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(data, file, ensure_ascii=True, separators=(",", ":"))
                    file.flush()
                    os.fsync(file.fileno())
                os.chmod(file_path, 0o600)
                os.replace(file_path, self.path)
            except (OSError, ValueError):
                raise InputError("Could not save the OpenAI-compatible provider file.") from None
            finally:
                if file_path is not None:
                    Path(file_path).unlink(missing_ok=True)
            self._data = data

    @staticmethod
    def check_url(base_url, *, allow_insecure=False):
        invalid = "Enter an https URL ending in /v1 (a loopback http URL is also allowed)."
        if not isinstance(base_url, str) or not base_url or len(base_url) > 2048:
            raise InputError(invalid)
        if any(char.isspace() or ord(char) < 32 for char in base_url):
            raise InputError(invalid)
        try:
            url = urlsplit(base_url)
            port = url.port
        except ValueError:
            raise InputError(invalid) from None
        host = url.hostname
        if (url.scheme not in ("http", "https") or not host or url.username is not None
                or url.password is not None or url.query or url.fragment
                or not url.path.rstrip("/").endswith("/v1") or port == 0):
            raise InputError(invalid)
        if url.scheme == "http" and host not in LOOPBACK:
            if not allow_insecure:
                raise InputError("Use https for a remote endpoint, a loopback http URL, "
                                 "or allow insecure http for this provider.")
            logger.warning("Provider endpoint %s uses plaintext http; the API key travels "
                           "unencrypted. Continuing at the operator's request.", base_url)
        return base_url.rstrip("/")

    @staticmethod
    def check_key(api_key):
        if not isinstance(api_key, str) or not api_key.strip():
            raise InputError("Enter the provider API key.")
        key = api_key.strip()
        if len(key.encode()) > max_key() or not key.isascii() or any(ord(char) < 33 for char in key):
            raise InputError("The API key contains unsupported characters.")
        return key

    @staticmethod
    def check_name(name):
        if not isinstance(name, str):
            raise InputError("Enter a provider name.")
        name = name.strip()
        if not name or len(name.encode()) > max_name():
            raise InputError(f"Enter a provider name of at most {max_name()} bytes.")
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise InputError("The provider name cannot contain control characters.")
        return name

    @staticmethod
    def check_models(models):
        if models is None:
            return []
        if not isinstance(models, list) or len(models) > max_models():
            raise InputError(f"Enter up to {max_models()} model IDs for this provider.")
        result = []
        for model in models:
            if not isinstance(model, str):
                raise InputError("Model IDs must be text.")
            model = model.strip()
            if MODEL.fullmatch(model) is None:
                raise InputError("Enter a valid model ID, for example deepseek/deepseek-v4.1-flash.")
            if model not in result:
                result.append(model)
        return result

    @staticmethod
    def check_vision(value):
        """Validate an operator's per-model vision override.

        A key may name any valid model ID, not only one this provider declares: a core card
        can run a conversation-only model, and the operator still decides whether it reads
        images.
        """
        if not isinstance(value, dict) or len(value) > max_models():
            raise InputError("Model vision overrides must be a map of model IDs to true or false.")
        result = {}
        for model, flag in value.items():
            if not isinstance(model, str) or MODEL.fullmatch(model) is None or not isinstance(flag, bool):
                raise InputError("A vision override must name a valid model ID and be true or false.")
            result[model] = flag
        return result

    @staticmethod
    def _prune_vision(value, old_models, new_models):
        """Drop overrides for declared models this provider no longer declares.

        An entry that names a model never declared for this provider belongs to a
        conversation-only card and is preserved; an entry for a model this provider
        declared and the operator has now removed is stale.
        """
        stale = set(old_models) - set(new_models)
        return {model: flag for model, flag in (value or {}).items() if model not in stale}

    @staticmethod
    def _key(provider_id):
        if not isinstance(provider_id, str) or ID.fullmatch(provider_id) is None:
            raise InputError("Choose a saved OpenAI-compatible provider.")
        return provider_id

    def _entry(self, provider_id):
        with self._lock:
            entry = self._data["providers"].get(provider_id)
        if entry is None:
            raise InputError("Choose a saved OpenAI-compatible provider.")
        return dict(entry)

    @staticmethod
    def _public(provider_id, entry):
        return {"id": provider_id, "name": entry["name"], "baseUrl": entry["base_url"],
                "hasKey": bool(entry["api_key"]), "models": list(entry.get("models", [])),
                "vision": dict(entry.get("vision") or {}),
                "detected_vision": dict(entry.get("detected_vision") or {}),
                "allowInsecure": bool(entry.get("allow_insecure"))}

    def list(self):
        with self._lock:
            providers = self._data["providers"]
            return [self._public(provider_id, entry)
                    for provider_id, entry in sorted(providers.items(), key=lambda item: (item[1]["name"].casefold(), item[0]))]

    def status(self):
        return {"providers": self.list()}

    def get(self, provider_id):
        provider_id = self._key(provider_id)
        entry = self._entry(provider_id)
        return self._public(provider_id, entry)

    def discover_models(self, provider_id, extra_models=()):
        """Read a saved endpoint's catalog and record what it reports about image input.

        The catalogue is the source of ``detected_vision`` for this provider's declared
        models plus any ``extra_models`` (a card's conversation-only model, which is not a
        declared agent runtime). Entries for other models are preserved; the rows are
        returned unchanged for the Settings picker. The key is never exposed and the model
        list is never overwritten.
        """
        provider_id = self._key(provider_id)
        entry = self._entry(provider_id)
        rows = self._discover_catalog(entry["base_url"], entry["api_key"], saved=True,
                                      allow_insecure=bool(entry.get("allow_insecure")))
        wanted = set(entry.get("models", []))
        wanted.update(model for model in extra_models
                      if isinstance(model, str) and MODEL.fullmatch(model) is not None)
        detected = {row["id"]: row["vision"] for row in rows
                    if isinstance(row.get("vision"), bool) and row["id"] in wanted}
        # Recompute the wanted models from this catalogue pass so a dropped row stops
        # claiming image support; keep entries for models outside this pass (a card
        # model not in the catalogue now). A wanted model the catalogue is silent about
        # keeps its last value, so a value learned on a turn (record_vision) survives a
        # later Detect.
        existing = entry.get("detected_vision") or {}
        merged = {model: flag for model, flag in existing.items() if model not in wanted}
        for model in wanted:
            if model in detected:
                merged[model] = detected[model]
            elif isinstance(existing.get(model), bool):
                merged[model] = existing[model]
        if merged != existing:
            with self._lock:
                providers = dict(self._data["providers"])
                stored = dict(providers[provider_id])
                stored["detected_vision"] = merged
                providers[provider_id] = stored
                self._save({"version": 2, "providers": providers})
        return rows

    def record_vision(self, provider_id, model_id, flag):
        """Persist what a real turn observed about a model's image support.

        The observation is stored as the model's detected value, so the operator's
        explicit override still wins and Settings shows the learned result. The file
        is written only when the value actually changes: a settled model costs no
        write on every turn. Returns whether it changed.
        """
        provider_id = self._key(provider_id)
        if (not isinstance(model_id, str) or MODEL.fullmatch(model_id) is None
                or not isinstance(flag, bool)):
            raise InputError("A vision record must name a valid model ID and be true or false.")
        with self._lock:
            entry = self._data["providers"].get(provider_id)
            if entry is None:
                raise InputError("Choose a saved OpenAI-compatible provider.")
            current = dict(entry.get("detected_vision") or {})
            if current.get(model_id) is flag:
                return False
            if model_id not in current and len(current) >= max_models():
                # Never write a map the loader would reject on the next read.
                return False
            current[model_id] = flag
            providers = dict(self._data["providers"])
            stored = dict(providers[provider_id])
            stored["detected_vision"] = current
            providers[provider_id] = stored
            self._save({"version": 2, "providers": providers})
        return True

    def preview_models(self, base_url, api_key=None, *, allow_insecure=False):
        """Discover a draft URL using only the explicitly supplied credential."""
        return self._discover_catalog(base_url, self.check_key(api_key) if api_key is not None else "",
                                      allow_insecure=allow_insecure)

    def _discover_catalog(self, base_url, key, *, saved=False, allow_insecure=False):
        from urllib.error import HTTPError
        from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        base = self.check_url(base_url, allow_insecure=allow_insecure)
        headers = {"Accept": "application/json", "User-Agent": "Control-Room/1.0"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(
                Request(base + "/models", headers=headers), timeout=10
            ) as response:
                raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise InputError("The endpoint's model catalog exceeds the response limit.")
            payload = json.loads(raw)
        except HTTPError as error:
            status = error.code
            error.close()
            if status in (401, 403):
                if not key:
                    raise InputError("The endpoint requires an API key. Enter one and retry.") from None
                raise InputError("The endpoint rejected the saved API key." if saved else
                                 "The endpoint rejected this API key.") from None
            raise InputError(f"The endpoint returned HTTP {status} while listing models.") from None
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise InputError("Could not read a JSON model catalog from the saved endpoint.") from None
        rows = payload.get("data", payload.get("models")) if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise InputError("The endpoint did not return a model list.")
        catalog = {}
        for row in rows:
            if isinstance(row, dict):
                model_id, name, vision = row.get("id"), row.get("name"), _row_vision(row)
            else:
                model_id, name, vision = row, None, None
            if not isinstance(model_id, str) or MODEL.fullmatch(model_id) is None:
                continue
            known = catalog.get(model_id)
            if known is None:
                catalog[model_id] = {"id": model_id, "name": name if isinstance(name, str) and name else model_id,
                                     "vision": vision}
            elif known["vision"] is None and vision is not None:
                known["vision"] = vision
                if isinstance(name, str) and name and known["name"] == model_id:
                    known["name"] = name
        return list(catalog.values())

    def label(self, provider_id):
        return self._entry(self._key(provider_id))["name"]

    def configure(self, body):
        if not isinstance(body, dict) or body.keys() - {"id", "name", "baseUrl", "apiKey", "models", "vision", "allowInsecure"}:
            raise InputError("Provide a provider name and base URL.")
        if "name" not in body or "baseUrl" not in body:
            raise InputError("Provide a provider name and base URL.")
        name = self.check_name(body["name"])
        existing = None
        provider_id = body.get("id")
        if provider_id is not None:
            provider_id = self._key(provider_id)
            existing = self._entry(provider_id)
        if body.get("allowInsecure") is None:
            allow_insecure = bool(existing.get("allow_insecure")) if existing is not None else False
        elif isinstance(body["allowInsecure"], bool):
            allow_insecure = body["allowInsecure"]
        else:
            raise InputError("The insecure-http setting must be true or false.")
        base_url = self.check_url(body["baseUrl"], allow_insecure=allow_insecure)
        if body.get("apiKey") is None:
            api_key = existing["api_key"] if existing is not None else ""
        else:
            api_key = self.check_key(body["apiKey"])
        if body.get("models") is None:
            models = list(existing["models"]) if existing is not None else []
        else:
            models = self.check_models(body["models"])
        old_models = list(existing.get("models", [])) if existing is not None else []
        if body.get("vision") is None:
            vision = (self._prune_vision(existing.get("vision"), old_models, models)
                      if existing is not None else {})
        else:
            vision = self.check_vision(body["vision"])
        detected = (self._prune_vision(existing.get("detected_vision"), old_models, models)
                    if existing is not None else {})
        entry = {"name": name, "base_url": base_url, "api_key": api_key, "models": models,
                 "vision": vision, "detected_vision": detected, "allow_insecure": allow_insecure}
        with self._lock:
            providers = dict(self._data["providers"])
            if existing is None:
                provider_id = secrets.token_hex(16)
                while provider_id in providers:
                    provider_id = secrets.token_hex(16)
                if len(providers) >= MAX_PROVIDERS:
                    raise InputError("Control Room already has the maximum number of OpenAI-compatible providers.")
            providers[provider_id] = entry
            self._save({"version": 2, "providers": providers})
        return self._public(provider_id, entry)

    def remove(self, provider_id):
        provider_id = self._key(provider_id)
        with self._lock:
            providers = dict(self._data["providers"])
            entry = providers.pop(provider_id, None)
            if entry is None:
                raise InputError("Choose a saved OpenAI-compatible provider.")
            self._save({"version": 2, "providers": providers})
        return self._public(provider_id, entry)

    def credentials(self, provider_id):
        entry = self._entry(self._key(provider_id))
        if not entry["api_key"]:
            raise InputError("Set the API key for this OpenAI-compatible provider in Settings first.")
        return entry["base_url"], entry["api_key"]

    def agent_snapshot(self, provider_id):
        """Resolve a private agent's URL and key from the same saved revision."""
        provider_id = self._key(provider_id)
        entry = self._entry(provider_id)
        return self._public(provider_id, entry), entry["api_key"]

    def agent_providers(self):
        """Providers that declare model IDs, so they can back an Oh My Pi agent runtime.

        The base URL and model IDs are safe to expose; the key is read separately
        via credentials() and injected by the caller, never copied into a profile file.
        """
        with self._lock:
            providers = self._data["providers"]
            rows = []
            for provider_id, entry in sorted(providers.items(),
                                              key=lambda item: (item[1]["name"].casefold(), item[0])):
                models = [model for model in entry.get("models", []) if MODEL.fullmatch(model)]
                if models:
                    rows.append({"id": provider_id, "name": entry["name"],
                                 "baseUrl": entry["base_url"], "models": models,
                                 "vision": {model: flag for model, flag in (entry.get("vision") or {}).items()
                                            if model in models},
                                 "detected_vision": {model: flag for model, flag in (entry.get("detected_vision") or {}).items()
                                                     if model in models}})
            return rows

    def key_for(self, provider_id):
        """The stored bearer key for a provider, or an empty string when unset."""
        with self._lock:
            entry = self._data["providers"].get(provider_id)
        return entry["api_key"] if entry is not None else ""

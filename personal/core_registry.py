"""Execute core cards that live in another Control Room's registry.

One installation owns its cards; a second Control Room may be trusted to *name*
them. Mercury (`127.0.0.1:8765`) holds the main registry and selects a card for
a conversation or a local agentic turn; this host resolves that card, freezes its
execution definition for the turn and runs it against its own providers, without
copying a row into its personal card store.

The contract is `core-registry/v1`: this host advertises the registry ids it
trusts at ``GET /api/core-registry``, and a turn body carries ``coreRegistry``,
``coreDigest`` and ``coreSnapshot``. The card is always resolved from the trusted
registry itself — never from the submitted snapshot — so a caller cannot name a
model, endpoint or runtime it was not granted. A rename keeps a selection valid
(the display name is outside the digest); any change to the execution fields,
archiving, a missing card or an untrusted registry fails clearly with no
fallback to a personal card.
"""

import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import sqlite3

from identity_bridge import destination_fingerprint
from memories import InputError
from openai_provider import vision_state

PROTOCOL = "core-registry/v1"
# The per-turn view of a card, in the field order Mercury serializes it.
SNAPSHOT_FIELDS = ("id", "name", "endpoint", "model", "cli", "internet", "provider", "runtimeId", "effort")
# The execution identity: everything a turn's behaviour depends on. The display
# name is deliberately outside it, so a rename never invalidates a selection.
DIGEST_FIELDS = ("id", "endpoint", "model", "cli", "internet")
DIRECT_PLAN = "chatgpt-plan"
ID = re.compile(r"[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")
PAIRING_APP_ID = 0x43525031


def execution_digest(definition):
    """The canonical digest of a card's execution fields.

    Preserve the original five-field Mercury digest for Runtime default.
    Explicit effort requires a consumer that includes the sixth field.
    """
    canonical = {field: (definition or {}).get(field) for field in DIGEST_FIELDS}
    if (definition or {}).get("effort") is not None:
        canonical["effort"] = definition["effort"]
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class RegistryError(RuntimeError):
    """A trusted registry could not be reached, or answered unreadably."""


class CoreRegistryClient:
    """Read one trusted registry host over its established loopback routes.

    Authentication is the browser-pairing HMAC contract: the registry's private
    pairing database is read read-only for its key and port, and the resulting
    session cookie is presented with the loopback Host header. No credential is
    copied anywhere.
    """

    def __init__(self, data_root, port=None, timeout=15):
        self.data_root = Path(data_root)
        self._port = port
        self.timeout = timeout

    def _pairing(self):
        path = self.data_root / "browser-pairing.sqlite3"
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        except sqlite3.Error as error:
            raise RegistryError(f"The registry pairing state is unreadable: {error}") from None
        try:
            try:
                if db.execute("PRAGMA application_id").fetchone()[0] != PAIRING_APP_ID:
                    raise RegistryError("The registry pairing file has an unexpected format.")
                row = db.execute("SELECT key, port FROM pairing WHERE id=1").fetchone()
            except sqlite3.Error as error:
                raise RegistryError("The registry pairing file has an unexpected format.") from None
        finally:
            db.close()
        if not row or not isinstance(row[0], bytes) or len(row[0]) != 32:
            raise RegistryError("The registry pairing state is unavailable.")
        key, port = row
        if self._port is not None and self._port != port:
            raise RegistryError("The configured registry port does not match its pairing state.")
        host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
        session = hmac.digest(key, f"browser-session:{host}:".encode("ascii"), "sha256").hex()
        return host, port, f"control_room_session_{port}", session

    def request(self, path):
        host, port, cookie, session = self._pairing()
        conn = HTTPConnection("127.0.0.1", port, timeout=self.timeout)
        try:
            conn.request("GET", path, None, {
                "Host": host,
                "Cookie": f"{cookie}={session}",
                "Accept": "application/json",
            })
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        except (OSError, HTTPException, TimeoutError) as error:
            raise RegistryError(f"The core registry is unavailable: {error}") from None
        finally:
            conn.close()
        if status == 404:
            raise KeyError(path)
        if status != 200:
            raise RegistryError(f"The core registry answered HTTP {status}.")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise RegistryError("The core registry returned an unreadable response.") from None
        if not isinstance(result, dict):
            raise RegistryError("The core registry returned an unreadable response.")
        return result

    def cards(self):
        """Every active card the registry publishes, exactly as it projects them."""
        result = self.request("/api/core-presets")
        cards = result.get("presets")
        if not isinstance(cards, list):
            raise RegistryError("The core registry published no card list.")
        return [card for card in cards if isinstance(card, dict)]

    def card(self, preset_id):
        return self.request(f"/api/core-presets/{preset_id}")

    def destination(self, endpoint):
        """The trusted upstream base URL one endpoint id resolves to in this registry.

        Read read-only from the registry's own provider store
        (``openai-compatible.json``) — the same file the tool proxy resolves a
        routed turn from, so both ends settle the same upstream and the same
        fingerprint. The store is never logged, returned or copied.
        """
        store = self.data_root / "openai-compatible.json"
        try:
            data = json.loads(store.read_text(encoding="utf-8"))
        except OSError as error:
            raise RegistryError(f"The core registry's provider store is unreadable: {error}") from None
        except ValueError:
            raise RegistryError("The core registry's provider store is malformed.") from None
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, dict):
            raise RegistryError("The core registry's provider store is malformed.")
        provider = providers.get(endpoint)
        if not isinstance(provider, dict):
            raise RegistryError(f"The core endpoint {endpoint!r} is not a saved provider in its "
                                "registry.")
        base_url = str(provider.get("base_url") or "").rstrip("/")
        if not base_url:
            raise RegistryError(f"The core endpoint {endpoint!r} in its registry has no base URL.")
        return base_url


class CoreRegistryHub:
    """The host's trusted registries, and the resolution of one turn's core.

    ``registries`` is the deployment configuration: one entry per trusted
    registry with its data root, optional pinned port and the endpoint aliases
    that bind a registry endpoint id to a provider id in this host's own store.
    A registry that is not listed here is never resolved.
    """

    def __init__(self, providers=None, registries=None):
        self.providers = providers
        self.registries = {}
        self.clients = {}
        for entry in registries or ():
            self.add(entry)

    def add(self, entry):
        if not isinstance(entry, dict):
            raise ValueError("Each core registry must be an object.")
        registry_id = entry.get("id")
        if not isinstance(registry_id, str) or not registry_id.strip() or len(registry_id) > 64:
            raise ValueError("Each core registry needs a short id.")
        root = entry.get("data_root")
        if not isinstance(root, str) or not root.strip():
            raise ValueError(f"Core registry {registry_id} needs its Control Room data root.")
        port = entry.get("port")
        if port is not None and (not isinstance(port, int) or not 1 <= port <= 65535):
            raise ValueError(f"Core registry {registry_id} has an invalid port.")
        endpoints = entry.get("endpoints") or {}
        if not isinstance(endpoints, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in endpoints.items()):
            raise ValueError(f"Core registry {registry_id} has invalid endpoint aliases.")
        default = entry.get("default_endpoint")
        if "default_endpoint" in entry and (not isinstance(default, str) or not default.strip()):
            raise ValueError(f"Core registry {registry_id} has an invalid default endpoint.")
        if registry_id in self.registries:
            raise ValueError(f"Core registry {registry_id} is already trusted.")
        self.registries[registry_id] = {"id": registry_id, "data_root": root, "port": port,
                                        "endpoints": dict(endpoints), "default_endpoint": default}
        self.clients[registry_id] = CoreRegistryClient(root, port)

    def status(self):
        """The contract advertisement Mercury probes before it starts any turn."""
        return {"protocol": PROTOCOL, "registries": [{"id": key} for key in self.registries]}

    @property
    def default(self):
        return next(iter(self.registries), None)

    def entry(self, registry_id):
        if registry_id is None:
            registry_id = self.default
        if registry_id not in self.registries:
            raise InputError(
                f"This host does not trust core registry {registry_id!r}, so it cannot execute one of its "
                "cores. Register it in the host's core-registry configuration first."
            )
        return self.registries[registry_id]

    def _endpoint(self, registry, endpoint):
        """This host's provider id for a registry card's endpoint.

        Explicit aliases override the optional registry-wide proxy. Without
        either, the endpoint id is used as-is, which is
        how a mirrored provider store (or a shared local endpoint) resolves. An
        endpoint this host cannot bind is refused rather than passed on as an id
        its provider store does not know.
        """
        local = registry["endpoints"].get(endpoint, registry["default_endpoint"] or endpoint)
        if self.providers is None:
            raise InputError("This host has no OpenAI-compatible provider store to bind a registry core to.")
        try:
            self.providers.get(local)
        except InputError:
            raise InputError(
                f"The core's endpoint {endpoint!r} is not bound on this host. Save that provider in "
                "Settings, or map it to a saved provider under this registry's endpoint aliases."
            ) from None
        return local

    def _project(self, registry, card, digest, destination=None):
        endpoint = card.get("endpoint")
        runtime_id = card.get("runtimeId")
        provider = card.get("provider")
        local = endpoint
        if provider == "openai-compatible" and endpoint:
            # This host runs the card against its own provider id for that endpoint.
            local = self._endpoint(registry, endpoint)
            runtime_id = local
        internet = card.get("internet")
        return {
            "id": card.get("id"), "name": card.get("name"),
            "endpoint": local, "model": card.get("model"), "cli": card.get("cli"),
            "internet": True if internet is None else bool(internet),
            "contextWindow": card.get("contextWindow"), "maxTokens": card.get("maxTokens"),
            "parentId": card.get("parentId"), "archived": bool(card.get("archived")),
            "sealedAt": card.get("sealedAt"), "sealOrigin": card.get("sealOrigin"),
            "runtimeId": runtime_id, "provider": provider, "effort": card.get("effort"),
            "vision": (vision_state(self.providers.get(local), card.get("model"))
                       if local and card.get("model") else None),
            "registry": registry["id"], "digest": digest, "registryEndpoint": endpoint,
            "registryDestination": destination,
        }

    def cards(self):
        """Every active card of every trusted registry, projected as this host runs it.

        A registry that is down or unreadable contributes no cards: the personal
        dashboard must still open, and an actual turn against it fails clearly.
        """
        out = []
        for registry_id, registry in self.registries.items():
            try:
                cards = self.clients[registry_id].cards()
            except (RegistryError, KeyError):
                continue
            for card in cards:
                try:
                    out.append(self._project(registry, card, execution_digest(card)))
                except InputError:
                    # An endpoint this host cannot bind is not a card it can offer.
                    continue
        return out

    def resolve(self, preset_id, *, registry=None, digest=None, snapshot=None, allow_archived=False):
        """Freeze one turn's core definition from its trusted registry.

        ``registry``/``digest``/``snapshot`` are the caller's reference: the
        registry id it selected from, the digest it selected, and the snapshot it
        resolved. All three are verified against the registry's own current
        definition, and none of their execution fields are trusted as the
        definition — the registry's card is.
        """
        if not isinstance(preset_id, str) or ID.fullmatch(preset_id) is None:
            raise InputError("Choose a saved core card to run.")
        if digest is not None and (not isinstance(digest, str) or DIGEST.fullmatch(digest) is None):
            raise InputError("Invalid core digest.")
        if snapshot is not None and not isinstance(snapshot, dict):
            raise InputError("Invalid core snapshot.")
        # A caller that names its registry is held to it; a caller that names none
        # (the dashboard) is resolved against the trusted registries in order, so
        # a card of any trusted registry is reachable by id.
        candidates = [self.entry(registry)] if registry is not None else [
            self.registries[key] for key in self.registries]
        card = entry = None
        for candidate in candidates:
            try:
                card = self.clients[candidate["id"]].card(preset_id)
            except KeyError:
                continue
            entry = candidate
            break
        if entry is None:
            raise InputError("That core card no longer exists in any registry this host trusts.")
        if not isinstance(card, dict) or card.get("id") != preset_id:
            raise RegistryError("The core registry returned an unreadable card.")
        current = execution_digest(card)
        if digest is not None and digest != current:
            raise InputError("That core card changed after it was selected. Select it again.")
        if snapshot is not None and (snapshot.get("id") != preset_id or execution_digest(snapshot) != current):
            raise InputError("That core card changed after it was selected. Select it again.")
        if card.get("archived") and not allow_archived:
            raise InputError("This core is archived. Select an active card.")
        # Bind the trusted upstream at selection: the fingerprint of the base URL
        # the registry's own provider store gives this endpoint, exactly what the
        # tool proxy resolves a routed turn from. A store that cannot be read, or
        # that no longer holds the endpoint, fails the selection here.
        destination = None
        if card.get("provider") == "openai-compatible" and card.get("endpoint"):
            destination = destination_fingerprint(
                self.clients[entry["id"]].destination(card["endpoint"]))
        return self._project(entry, card, current, destination=destination)


class RegistryPresets:
    """Read-through over the personal card store and the trusted registries.

    Only reads widen: ``get``, ``lookup`` and ``list`` accept a registry card id
    so the dashboard, simple-chat and native/start can name one without copying a
    row into the personal store. Creating, renaming, archiving, assignments and
    delegations all stay on the personal store, unchanged.
    """

    def __init__(self, personal, hub):
        self.personal = personal
        self.hub = hub

    def __getattr__(self, name):
        return getattr(self.personal, name)

    def list(self):
        return self.personal.list() + self.hub.cards()

    def get(self, preset_id):
        try:
            return self.personal.get(preset_id)
        except KeyError:
            return self.hub.resolve(preset_id)

    def lookup(self, preset_id):
        try:
            return self.personal.lookup(preset_id)
        except KeyError:
            return self.hub.resolve(preset_id, allow_archived=True)


def load_registries(path):
    """Parse the host's trusted-registry file.

    An absent file means no registry is trusted: the contract is still advertised
    (empty), so a caller probing it learns the host cannot execute registry cores
    rather than falling back to a personal card.
    """
    if path is None:
        return []
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("The core-registry configuration must be a JSON array.")
    return rows

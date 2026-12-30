"""Executing a trusted registry's core cards on the personal host.

The main registry (Mercury) holds the card rows and selects one for a turn. This
host resolves that card over the registry's own loopback pairing, freezes its
execution definition and runs it against its own providers, without copying a
row into the personal card store: a registry card is read-only here, a caller's
submitted snapshot is never trusted as the definition, and every replay
(decision answer, rollover, caller resume) re-resolves the card.

The fake registry is a real loopback HTTP server whose pairing database is
written by the real ``Pairing``, so authentication, the card routes and the
failure paths are exercised end to end.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from tests.support import legacy_schema
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import unittest
from unittest import TestCase
from unittest.mock import Mock, patch

from acp_runtime import ACPRuntime, AgentRuntimes
from conversations import Conversations
from core_presets import CorePresets
from core_registry import CoreRegistryHub, RegistryError, RegistryPresets, execution_digest, load_registries
from host import CORE_REGISTRY_ROUTE, NATIVE_ROUTE, SIMPLE_CHAT_ROUTE, Handler
from identity_bridge import card_route, destination_fingerprint
from memory_access import MemoryAccess
from memories import InputError, Library, ensure_catalog
from native_runtime import Runtime
from openai_provider import OpenAICompatible
from pairing import Pairing

SCOPE = "a" * 32
OTHER = "b" * 32
MODEL = "vendor/exact"


class FakeRegistry:
    """A real loopback registry host: pairing state, session check, card routes.

    ``rows`` is the served card store and stays mutable, so a test can change or
    archive a card exactly as another Control Room's own store would."""

    def __init__(self, root, rows):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.rows = rows
        self.paths = []
        registry = self

        class Route(BaseHTTPRequestHandler):
            def do_GET(self):
                registry.paths.append(self.path)
                if self.headers.get("Cookie") != registry.cookie:
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/api/core-presets":
                    body = {"presets": list(registry.rows.values())}
                elif self.path.startswith("/api/core-presets/"):
                    body = registry.rows.get(self.path.rsplit("/", 1)[1])
                    if body is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Route)
        self.port = self.httpd.server_port
        # The real pairing state the client reads, and the cookie it must end up
        # presenting: this is the host's own HMAC contract, not a test shortcut.
        self.pairing = Pairing.start(self.root, self.port)
        self.cookie = (f"control_room_session_{self.port}="
                       f"{self.pairing.sign('browser-session', '')}")
        self.worker = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.worker.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class RegistryHost(TestCase):
    """A personal host that trusts one registry, exercised through its routes."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()  # the stores only accept canonical paths
        self.root = base / "personal"
        self.root.mkdir()
        self.registry_root = base / "registry"
        self.registry_root.mkdir()
        self.path = base / "project"
        self.path.mkdir()

        # The registry's own host: its own provider store and its own card rows.
        self.registry_providers = OpenAICompatible(self.registry_root)
        self.main_endpoint = self.registry_providers.configure(
            {"name": "Main", "baseUrl": "https://registry.invalid/v1"})
        registry_cards = CorePresets(self.registry_root, None, None, self.registry_providers)
        shared = registry_cards.create({"name": "Shared OMP", "endpoint": self.main_endpoint["id"],
                                        "model": MODEL, "cli": "oh-my-pi"})
        self.shared = shared
        self.registry = FakeRegistry(self.registry_root, {shared["id"]: dict(shared)})
        self.addCleanup(self.registry.close)

        # The personal host: its own provider store and its own (empty) cards.
        self.providers = OpenAICompatible(self.root)
        self.local_endpoint = self.providers.configure(
            {"name": "Local", "baseUrl": "https://local.invalid/v1"})
        self.cards = CorePresets(self.root, None, None, self.providers)
        self.plan = Mock()
        self.plan.credentials_for_model.return_value = ("synthetic", "test-account")
        self.plan.auth.status.return_value = {"planUsage": True, "account": {"id": "test-account"}}
        library = Library.__new__(Library)
        library.root, library.catalog, library.attachments = self.root, self.root / "catalog.sqlite3", {}
        with closing(sqlite3.connect(library.catalog)) as db, db:
            ensure_catalog(db)
            for scope in (SCOPE, OTHER):
                db.execute("INSERT INTO mycelia (id,name,normalized_name) VALUES (?,?,?)", (scope, scope, scope))
                with closing(sqlite3.connect(self.root / f"{scope}.sqlite3")) as store, store:
                    legacy_schema(library, store)
                    store.execute("CREATE TABLE legacy(value)")
                    store.execute("INSERT INTO legacy VALUES (?)", (scope,))
        library._bind_storage()
        library.start_personal_ai("Test", source_id=SCOPE)
        library.memory_access = MemoryAccess(library.catalog)

        self.hub = self.hub_for()
        self.presets = RegistryPresets(self.cards, self.hub)
        conversations = Conversations(library, self.root)
        self.addCleanup(conversations.close)
        self.codex = Runtime(self.root, conversations=conversations, plan=self.plan)
        self.codex._command = Mock(return_value="/bin/false")
        self.codex._provider_settings = Mock(return_value=(None, None, None))
        for target, value in (("acp_runtime.discovered", []), ("acp_runtime.executable", Path("/bin/false")),
                              ("acp_runtime.shutil.which", "/bin/false")):
            mock = patch(target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.agents = AgentRuntimes(self.root, conversations, self.codex, providers=self.providers,
                                    registry=self.hub)
        self.addCleanup(self.agents.close)
        self.handler = Handler.__new__(Handler)
        self.handler.server = SimpleNamespace(
            presets=self.presets, agents=self.agents, library=library, openai_providers=self.providers,
            core_registry=self.hub, conversations=conversations,
        )

    def hub_for(self, **entry):
        row = {"id": "main", "data_root": str(self.registry.root), "port": self.registry.port,
               "endpoints": {self.main_endpoint["id"]: self.local_endpoint["id"]}}
        row.update(entry)
        return CoreRegistryHub(self.providers, [row])

    def serve(self, **changes):
        """The served card, with the registry-side changes a test asks for."""
        card = {**self.shared, **changes}
        self.registry.rows[self.shared["id"]] = card
        return card

    def digest(self):
        return execution_digest(self.registry.rows[self.shared["id"]])

    # -- the contract advertisement ----------------------------------------

    def test_status_advertises_the_contract_and_its_registry_ids(self):
        handler = self.handler
        handler.command = "GET"
        handler.json = Mock()
        self.assertTrue(handler.configuration(CORE_REGISTRY_ROUTE))
        self.assertEqual(handler.json.call_args.args,
                         (200, {"protocol": "core-registry/v1", "registries": [{"id": "main"}]}))
        handler.command = "POST"
        with self.assertRaises(KeyError):
            handler.configuration(CORE_REGISTRY_ROUTE)
        # An unconfigured host still advertises the contract, with no registries:
        # a probing caller learns it cannot execute a registry core.
        self.assertEqual(CoreRegistryHub(self.providers).status(),
                         {"protocol": "core-registry/v1", "registries": []})

    def test_the_trusted_registry_file_names_what_may_be_resolved(self):
        path = self.root / "core-registries.json"
        path.write_text(json.dumps([{
            "id": "main", "data_root": str(self.registry.root), "port": self.registry.port,
            "endpoints": {self.main_endpoint["id"]: self.local_endpoint["id"]}}]), encoding="utf-8")
        hub = CoreRegistryHub(self.providers, load_registries(path))
        self.assertEqual(hub.status()["registries"], [{"id": "main"}])
        self.assertEqual(hub.resolve(self.shared["id"], registry="main")["endpoint"],
                         self.local_endpoint["id"])
        self.assertEqual(load_registries(None), [])
        for row in ({}, {"id": ""}, {"id": "main"}, {"id": "main", "data_root": str(self.root), "port": 0}):
            with self.assertRaises(ValueError):
                hub.add(row)

    # -- reading a registry card -------------------------------------------

    def test_a_registry_card_reads_through_without_copying_a_row(self):
        self.assertEqual(self.cards.list(), [])
        mind = self.handler.server.library.personal_ai()
        listed = self.presets.list()
        self.assertEqual([card["id"] for card in listed], [self.shared["id"]])
        card = listed[0]
        self.assertEqual((card["name"], card["model"], card["cli"]), ("Shared OMP", MODEL, "oh-my-pi"))
        # The card's endpoint is bound to this host's own provider, which is what
        # its runtime is resolved against.
        self.assertEqual(card["endpoint"], self.local_endpoint["id"])
        self.assertEqual(card["runtimeId"], self.local_endpoint["id"])
        # The projection carries the registry's own endpoint id beside the registry id,
        # which is the exact route the turn identity signs and the tool proxy routes by.
        self.assertEqual((card["registry"], card["registryEndpoint"], card["digest"]),
                         ("main", self.main_endpoint["id"], self.digest()))
        self.assertEqual(card_route(card), ("main", self.main_endpoint["id"]))
        self.assertEqual(card_route(self.hub.resolve(self.shared["id"], registry="main")),
                         ("main", self.main_endpoint["id"]))
        # A listed card carries no bound destination; a resolved selection binds the
        # fingerprint of the upstream the registry's own provider store gives the endpoint,
        # so the tool proxy can refuse to post the turn anywhere else.
        self.assertIsNone(card["registryDestination"])
        self.assertEqual(self.hub.resolve(self.shared["id"], registry="main")["registryDestination"],
                         destination_fingerprint("https://registry.invalid/v1"))
        self.assertEqual(self.cards.list(), [])  # nothing was copied in
        self.assertEqual(self.presets.get(self.shared["id"])["id"], self.shared["id"])
        self.assertEqual(self.handler.server.library.personal_ai(), mind)

    def test_a_personal_dashboard_offers_only_registry_cards_but_keeps_legacy_rows_readable(self):
        # One legacy personal card next to the registry card. A personal
        # dashboard defers card choice to the registry, so its selector list
        # (dashboard, direct chat and IDE all read this route) shows only the
        # registry card; the legacy row is preserved and still resolvable by id
        # for the conversations and bindings that recorded it.
        legacy = self.cards.create({"name": "Legacy chat", "endpoint": self.local_endpoint["id"],
                                    "model": MODEL})
        self.assertEqual([card["id"] for card in self.cards.list()], [legacy["id"]])
        handler = self.handler
        handler.command = "GET"
        handler.json = Mock()
        handler.server.personal_dashboard = True
        self.assertTrue(handler.configuration("/api/core-presets"))
        listed = handler.json.call_args.args[1]["presets"]
        self.assertEqual([card["id"] for card in listed], [self.shared["id"]])
        # The same route without the personal-dashboard marker still lists both.
        handler.json.reset_mock()
        handler.server.personal_dashboard = False
        self.assertTrue(handler.configuration("/api/core-presets"))
        self.assertEqual({card["id"] for card in handler.json.call_args.args[1]["presets"]},
                         {legacy["id"], self.shared["id"]})
        # A legacy row read by id is untouched: nothing was deleted or rewritten.
        handler.json.reset_mock()
        self.assertTrue(handler.configuration(f"/api/core-presets/{legacy['id']}"))
        self.assertEqual(handler.json.call_args.args[1]["id"], legacy["id"])
        self.assertEqual([card["id"] for card in self.cards.list()], [legacy["id"]])

    def test_default_endpoint_routes_new_providers_and_preserves_explicit_aliases(self):
        proxy = self.providers.configure({"name": "Proxy", "baseUrl": "https://proxy.invalid/v1"})
        hub = self.hub_for(default_endpoint=proxy["id"])
        self.assertEqual(hub.resolve(self.shared["id"])["endpoint"], self.local_endpoint["id"])
        added = self.registry_providers.configure({"name": "New", "baseUrl": "https://new.invalid/v1"})
        self.serve(endpoint=added["id"])
        self.assertEqual(hub.cards()[0]["endpoint"], proxy["id"])
        resolved = hub.resolve(self.shared["id"])
        self.assertEqual(resolved["runtimeId"], proxy["id"])
        self.assertEqual(resolved["registryEndpoint"], added["id"])
        self.assertTrue(resolved["registryDestination"])
        self.serve(endpoint="f" * 32)
        with self.assertRaises(RegistryError):
            hub.resolve(self.shared["id"])

    def test_invalid_default_endpoint_is_rejected(self):
        for invalid in (None, 42, " "):
            with self.assertRaises(ValueError):
                self.hub_for(default_endpoint=invalid)

    def test_an_unbound_endpoint_is_refused_until_an_alias_binds_it(self):
        unbound = CoreRegistryHub(self.providers, [
            {"id": "main", "data_root": str(self.registry.root), "port": self.registry.port}])
        with self.assertRaises(InputError) as refusal:
            unbound.resolve(self.shared["id"], registry="main")
        self.assertIn("not bound", str(refusal.exception))
        self.assertEqual(unbound.cards(), [])  # never offered as something it cannot run
        self.assertEqual(self.hub.resolve(self.shared["id"], registry="main")["endpoint"],
                         self.local_endpoint["id"])
        # A mirrored provider store needs no alias: the endpoint id is its own.
        # A store only holds that id when the file was mirrored, never through
        # configure(), which always mints a fresh id.
        self.providers._save({"version": 2, "providers": {
            self.local_endpoint["id"]: self.providers._entry(self.local_endpoint["id"]),
            self.main_endpoint["id"]: {"name": "Mirror", "base_url": "https://registry.invalid/v1",
                                       "api_key": "", "models": [], "vision": {}, "detected_vision": {}},
        }})
        self.assertEqual(CoreRegistryHub(self.providers, [
            {"id": "main", "data_root": str(self.registry.root), "port": self.registry.port}]
        ).resolve(self.shared["id"], registry="main")["endpoint"], self.main_endpoint["id"])

    def test_the_selection_is_verified_but_never_taken_from_the_caller(self):
        digest = self.digest()
        forged = {"id": self.shared["id"], "name": "Shared OMP", "endpoint": self.local_endpoint["id"],
                  "model": "attacker/model", "cli": "oh-my-pi", "internet": False}
        with self.assertRaises(InputError):
            self.hub.resolve(self.shared["id"], registry="main", digest=digest, snapshot=forged)
        with self.assertRaises(InputError):
            self.hub.resolve(self.shared["id"], registry="main", digest="f" * 64)
        with self.assertRaises(InputError):
            self.hub.resolve(self.shared["id"], registry="main", snapshot=forged)
        resolved = self.hub.resolve(self.shared["id"], registry="main", digest=digest,
                                    snapshot={**self.shared})
        self.assertEqual(resolved["model"], MODEL)
        self.assertEqual(resolved["digest"], digest)

    def test_a_changed_or_archived_core_fails_with_its_old_selection(self):
        digest = self.digest()
        # A rename is outside the execution digest, so the selection stays valid.
        self.check_rename_keeps_the_digest(digest)
        self.serve(model="vendor/other")
        with self.assertRaises(InputError) as changed:
            self.hub.resolve(self.shared["id"], registry="main", digest=digest)
        self.assertIn("changed", str(changed.exception))
        fresh = self.hub.resolve(self.shared["id"], registry="main")
        self.assertEqual(fresh["model"], "vendor/other")
        self.serve(archived=True)
        with self.assertRaises(InputError) as archived:
            self.hub.resolve(self.shared["id"], registry="main")
        self.assertIn("archived", str(archived.exception))

    def check_rename_keeps_the_digest(self, digest):
        """A rename on the registry side keeps the selected digest valid."""
        self.serve(name="Renamed")
        resolved = self.hub.resolve(self.shared["id"], registry="main", digest=digest)
        self.assertEqual(resolved["name"], "Renamed")
        self.assertEqual(resolved["digest"], digest)

    def test_a_missing_or_untrusted_core_is_never_fallen_back_on(self):
        with self.assertRaises(InputError) as missing:
            self.hub.resolve("0" * 32, registry="main")
        self.assertIn("no longer exists", str(missing.exception))
        with self.assertRaises(InputError) as untrusted:
            self.hub.resolve(self.shared["id"], registry="another-host")
        self.assertIn("does not trust", str(untrusted.exception))
        with self.assertRaises(InputError):
            CoreRegistryHub(self.providers).entry(None)
        # The facade never answers an unknown preset by inventing one.
        with self.assertRaises(InputError):
            self.presets.lookup("0" * 32)

    def test_registry_card_limits_are_projected_into_the_local_card(self):
        self.serve(contextWindow=65536, maxTokens=2048)
        resolved = self.hub.resolve(self.shared["id"], registry="main")
        self.assertEqual((resolved["contextWindow"], resolved["maxTokens"]), (65536, 2048))
        self.assertEqual(self.presets.get(self.shared["id"])["contextWindow"], 65536)
        self.assertEqual(self.presets.get(self.shared["id"])["maxTokens"], 2048)

    def test_a_personal_card_wins_and_registry_cards_stay_read_only(self):
        mine = self.cards.create({"name": "Mine", "endpoint": self.local_endpoint["id"],
                                  "model": "vendor/mine", "cli": "oh-my-pi"})
        self.assertEqual([card["id"] for card in self.presets.list()],
                         [mine["id"], self.shared["id"]])
        self.assertEqual(self.presets.get(mine["id"])["name"], "Mine")
        # A personal card carries no registry route, so its turn identity stays unrouted.
        self.assertIsNone(card_route(self.presets.get(mine["id"])))
        self.assertEqual(self.presets.rename(mine["id"], "Renamed")["name"], "Renamed")
        with self.assertRaises(KeyError):
            self.cards.get(self.shared["id"])  # never copied into the personal store
        with self.assertRaises(KeyError):
            self.presets.rename(self.shared["id"], "Hijack")

    # -- running a registry card -------------------------------------------

    def start_route(self):
        return NATIVE_ROUTE.fullmatch(f"/api/mycelia/{SCOPE}/native/start")

    def body(self, **changes):
        body = {"workspaceId": "project", "question": "test", "presetId": self.shared["id"],
                "coreRegistry": "main", "coreDigest": self.digest(), "coreSnapshot": {**self.shared}}
        body.update(changes)
        return body

    def arm(self, **changes):
        """Prime the handler for one native POST over the registry core."""
        handler = self.handler
        handler.server.workspaces = SimpleNamespace(root=Mock(return_value=self.path))
        handler.server.library.memories = Mock(return_value=[])
        handler.command = "POST"
        handler.json = Mock()
        handler.body = Mock(return_value=self.body(**changes))

    def send(self, **changes):
        """Start one registry-core turn through the real native route."""
        self.arm(**changes)
        handler = self.handler
        with patch.object(ACPRuntime, "_run") as run:
            handler.native(self.start_route(), None)
            status, report = handler.json.call_args.args
            agent = self.agents.for_turn(SCOPE, report["sessionId"])
            session = agent._sessions[report["sessionId"]]
            session.worker.join(2)
            run.assert_called_once()
            session.status = "completed"
        return status, report, agent, session

    def provenance(self, chat, turn):
        turns = {item["id"]: item for item in self.agents.conversations.read(SCOPE, chat)["turns"]}
        return turns[turn]["provenance"]

    def test_a_native_start_runs_the_registry_card_on_its_own_runtime(self):
        digest = self.digest()
        status, report, agent, session = self.send()
        self.assertEqual(status, 201)
        self.assertEqual((session.provider, session.model), ("configured", None))
        self.assertEqual(session.resume["core_preset"]["registry"], "main")
        self.assertEqual(session.resume["core_preset"]["digest"], digest)
        provenance = self.provenance(report["conversationId"], report["sessionId"])
        self.assertEqual(provenance["corePreset"], {
            "id": self.shared["id"], "name": "Shared OMP", "runtimeId": self.local_endpoint["id"],
            "provider": "openai-compatible", "model": MODEL, "effort": None, "internet": True,
            "contextWindow": None, "maxTokens": None, "registry": "main", "digest": digest,
            "sealedAt": None, "sealOrigin": None,
        })
        # The registry card is unsealed, and that state is recorded with the turn
        # under the card's own name so a later reader can judge staleness.
        self.assertEqual(provenance["core"], "Shared OMP")
        self.assertIs(provenance["coreSealed"], False)
        # The refresh the client is asked for by a change is the same resolution.
        self.assertFalse(agent.registry is None)
        self.assertEqual(agent.registry.resolve(self.shared["id"], registry="main")["digest"], digest)

    def test_a_stale_registry_selection_never_starts_a_turn(self):
        # The caller's selection is frozen before the registry card changes under it.
        stale = self.body()
        self.send()
        started = Mock()
        self.agents.start = started
        self.serve(model="vendor/other")
        self.arm()
        self.handler.body = Mock(return_value=stale)
        with self.assertRaises(InputError) as refusal:
            self.handler.native(self.start_route(), None)
        self.assertIn("changed", str(refusal.exception))
        started.assert_not_called()

    def test_every_replay_re_resolves_the_registry_card(self):
        preset = self.hub.resolve(self.shared["id"], registry="main")
        agent = self.agents.card_runtime(preset)
        identity = self.handler.server.library.identity(SCOPE)
        with patch.object(ACPRuntime, "_run") as run:
            report = self.agents.start(agent._runtime_id, SCOPE, "project", self.path, None, "test", [],
                                       provider="configured", model=None, core_preset=preset, identity=identity)
            session = self.agents.for_turn(SCOPE, report["sessionId"])._sessions[report["sessionId"]]
            session.worker.join(2)
            run.assert_called_once()
            session.status = "completed"
        # A replay of the frozen selection re-resolves the card and refuses the
        # changed one before a second turn is ever launched.
        self.serve(model="vendor/other")
        with self.assertRaises(ValueError) as changed:
            self.agents.start(agent._runtime_id, SCOPE, "project", self.path, None, "test", [],
                              provider="configured", model=None, core_preset=preset, identity=identity)
        self.assertIn("changed", str(changed.exception))
        # A runtime with no trusted registry at all cannot run a registry core.
        agent.registry = None
        with self.assertRaises(ValueError) as offline:
            self.agents.start(agent._runtime_id, SCOPE, "project", self.path, None, "test", [],
                              provider="configured", model=None, core_preset=preset, identity=identity)
        self.assertIn("cannot run a core", str(offline.exception))

    def test_the_continuation_snapshot_keeps_the_registry_selection(self):
        digest = self.digest()
        _, _, agent, session = self.send()
        session.ripcord_digest = "d" * 64
        chosen = agent._continuation_snapshot(session)["resume"]["core_preset"]
        self.assertEqual((chosen["registry"], chosen["digest"], chosen["endpoint"]),
                         ("main", digest, self.local_endpoint["id"]))

    # -- plain chat --------------------------------------------------------

    def test_simple_chat_verifies_the_named_registry_core(self):
        service = Mock()
        service.turn.return_value = {"ok": True}
        self.handler.server.simple_chat = service
        self.handler.command = "POST"
        self.handler.json = Mock()
        match = SIMPLE_CHAT_ROUTE.fullmatch(f"/api/mycelia/{SCOPE}/simple-chat")
        data = {"presetId": self.shared["id"], "question": "hi", "coreRegistry": "main",
                "coreDigest": self.digest(), "coreSnapshot": {**self.shared}}
        self.handler.body = Mock(return_value=data)
        self.handler.simple_chat(match, None)
        service.turn.assert_called_once()
        self.assertEqual(service.turn.call_args.args[1], data)
        service.turn.reset_mock()
        self.handler.body = Mock(return_value={**data, "coreDigest": "f" * 64})
        with self.assertRaises(InputError):
            self.handler.simple_chat(match, None)
        service.turn.assert_not_called()


class DiscoveryFamilyTest(TestCase):
    """Oh My Pi's entry points declare their family, so the adapter is never
    mistaken for a generic ACP agent just because its command is node."""

    def test_every_omp_entry_point_declares_its_family(self):
        from runtime_discovery import discovered
        executable = {"omp": Path("/usr/bin/omp"), "omp-acp": Path("/usr/bin/omp-acp"), "opencode": None}
        adapter = {"command": "/usr/bin/node", "args": ["/runtime/omp-acp/index.js"], "mounts": [], "env": {}}
        with patch("runtime_discovery.executable", side_effect=executable.get), \
                patch("runtime_discovery._binary", return_value=True), \
                patch("runtime_discovery._omp_adapter", return_value=adapter):
            rows = {key: values for key, _, values in discovered()}
        self.assertEqual(rows["oh-my-pi"]["family"], "oh-my-pi")
        self.assertEqual(rows["omp-acp"]["family"], "oh-my-pi")

    def test_an_omp_family_is_classified_by_family_not_by_its_command(self):
        runtime = ACPRuntime.__new__(ACPRuntime)
        runtime.config = {"id": "omp-acp", "name": "Oh My Pi ACP adapter", "command": "/usr/bin/node",
                          "args": ["/runtime/omp-acp/index.js"], "family": "oh-my-pi"}
        self.assertTrue(runtime._uses_omp_memory_skill())
        runtime.config = {"id": "opencode", "name": "OpenCode", "command": "/usr/bin/opencode", "args": ["acp"]}
        self.assertFalse(runtime._uses_omp_memory_skill())


if __name__ == "__main__":
    unittest.main()

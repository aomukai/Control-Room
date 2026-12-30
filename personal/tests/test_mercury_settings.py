"""The personal-dashboard mode, its write restrictions and the Mercury bridge.

A host started with a trusted core registry is a personal dashboard: it reports
that mode, refuses the writes that define a mind's execution (Control Room owns
them), and exposes Mercury's own settings API through the loopback tool proxy.
The Mercury client is exercised against a real loopback HTTP server, and the
rename path against a real disposable Library.

Run with PYTHONPATH=personal python3 -B -m pytest personal/tests -q.
"""

from contextlib import closing
import json
import os
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import mercury_settings
from host import AGENTIC_CORE_ROUTE, MERCURY_SETTINGS_ROUTE, Handler
from memories import InputError, Library, ensure_catalog
from pairing import Pairing

SCOPE = "a" * 32
HOST = "127.0.0.1:8877"
COOKIE = "control_room_session_8877=deadbeef"

class FakeMercury:
    """A real loopback Mercury settings proxy: records requests, serves one row."""

    def __init__(self, status=200, body=None, content_type="application/json"):
        self.requests = []
        self.status = status
        self.body = {} if body is None else body
        self.content_type = content_type
        outer = self

        class Route(BaseHTTPRequestHandler):
            def do_GET(self):
                outer._record(self)

            def do_POST(self):
                outer._record(self)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Route)
        self.port = self.httpd.server_port
        self.worker = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.worker.start()

    def _record(self, request):
        length = int(request.headers.get("Content-Length") or 0)
        raw = request.rfile.read(length) if length else b""
        self.requests.append({"method": request.command, "path": request.path,
                              "cookie": request.headers.get("Cookie"),
                              "host": request.headers.get("Host"), "body": raw})
        payload = self.body if isinstance(self.body, bytes) else (
            self.body.encode("utf-8") if isinstance(self.body, str)
            else json.dumps(self.body).encode("utf-8"))
        request.send_response(self.status)
        request.send_header("Content-Type", self.content_type)
        request.send_header("Content-Length", str(len(payload)))
        request.end_headers()
        request.wfile.write(payload)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class MercurySettingsClientTest(unittest.TestCase):
    """The stdlib-only client: the two routes, the cookie, and tolerance."""

    def setUp(self):
        self.proxy = FakeMercury(body={"cores": [{"id": SCOPE}]})
        self.addCleanup(self.proxy.close)

    def test_mercury_settings_cores_reads_and_forwards_the_cookie(self):
        status, payload = mercury_settings.cores(self.proxy.url, COOKIE, HOST)
        self.assertEqual((status, payload), (200, {"cores": [{"id": SCOPE}]}))
        request = self.proxy.requests[0]
        self.assertEqual((request["method"], request["path"]), ("GET", "/settings/cores"))
        self.assertEqual(request["cookie"], COOKIE)
        # Mercury verifies the pairing HMAC for the personal host's own loopback
        # name, so the port from the cookie name is what the Host must name.
        self.assertEqual(request["host"], "127.0.0.1:8877")

    def test_mercury_settings_select_posts_the_scope_and_core(self):
        status, _ = mercury_settings.select(self.proxy.url, COOKIE, HOST, "local", SCOPE)
        self.assertEqual(status, 200)
        request = self.proxy.requests[0]
        self.assertEqual((request["method"], request["path"]), ("POST", "/settings/select"))
        self.assertEqual(json.loads(request["body"]), {"scope": "local", "coreId": SCOPE})
        self.assertEqual(request["cookie"], COOKIE)
        self.assertEqual(request["host"], "127.0.0.1:8877")

    def test_mercury_settings_passes_through_an_error_status_and_body(self):
        proxy = FakeMercury(status=409, body={"error": "unknown core"})
        self.addCleanup(proxy.close)
        self.assertEqual(mercury_settings.select(proxy.url, COOKIE, HOST, "conversation", SCOPE),
                         (409, {"error": "unknown core"}))

    def test_mercury_settings_tolerates_a_non_json_body(self):
        proxy = FakeMercury(status=502, body="upstream exploded", content_type="text/plain")
        self.addCleanup(proxy.close)
        self.assertEqual(mercury_settings.cores(proxy.url, COOKIE, HOST), (502, {}))

    def test_mercury_settings_base_url_defaults_and_reads_the_environment(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CONTROL_ROOM_MERCURY_PROXY", None)
            self.assertEqual(mercury_settings.base_url(), "http://127.0.0.1:8878")
        with patch.dict(os.environ, {"CONTROL_ROOM_MERCURY_PROXY": "http://127.0.0.1:9999"}):
            self.assertEqual(mercury_settings.base_url(), "http://127.0.0.1:9999")


class MercurySettingsBridgeTest(unittest.TestCase):
    """The host route: presents this host's own verified session and passes status through."""

    def setUp(self):
        # A real pairing store: the bridge names the host and its session from
        # it, so the FakeMercury assertions check exactly what Mercury's HMAC
        # sees rather than a hand-written cookie string.
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pairing = Pairing.start(self.tmp.name, 8877)
        self.cookie = f"{self.pairing.cookie_name}={self.pairing.session}"
        self.assertEqual(self.pairing.host, HOST)

    def handler(self, cookie=COOKIE):
        handler = Handler.__new__(Handler)
        handler.headers = Message()
        if cookie is not None:
            handler.headers["Cookie"] = cookie
        handler.command = "GET"
        handler.json = Mock()
        handler.server = SimpleNamespace(pairing=self.pairing)
        return handler

    def test_mercury_settings_route_regex(self):
        self.assertEqual(MERCURY_SETTINGS_ROUTE.fullmatch("/api/mercury-settings/cores").group(1), "cores")
        self.assertEqual(MERCURY_SETTINGS_ROUTE.fullmatch("/api/mercury-settings/select").group(1), "select")
        self.assertIsNone(MERCURY_SETTINGS_ROUTE.fullmatch("/api/mercury-settings/other"))

    def test_mercury_bridge_presents_its_own_cookie_and_passes_the_status(self):
        proxy = FakeMercury(status=200, body={"cores": [{"id": SCOPE}]})
        self.addCleanup(proxy.close)
        with patch.dict(os.environ, {"CONTROL_ROOM_MERCURY_PROXY": proxy.url}):
            handler = self.handler()
            handler.mercury_settings("cores")
        self.assertEqual(handler.json.call_args.args, (200, {"cores": [{"id": SCOPE}]}))
        request = proxy.requests[0]
        self.assertEqual(request["cookie"], self.cookie)
        self.assertEqual(request["host"], HOST)
        self.assertEqual(request["path"], "/settings/cores")

    def test_the_bridge_sends_this_hosts_own_cookie_when_the_browser_has_several(self):
        # A browser paired with main Control Room (8765) first and this host
        # (8877) second sends both loopback cookies. Mercury checks the HMAC for
        # the 8877 host, so the bridge must present 8877's own session — the
        # first cookie in the header is 8765's and would be a 401.
        proxy = FakeMercury(status=200, body={"cores": []})
        self.addCleanup(proxy.close)
        both = f"control_room_session_8765={'f' * 64}; {self.cookie}"
        with patch.dict(os.environ, {"CONTROL_ROOM_MERCURY_PROXY": proxy.url}):
            handler = self.handler(cookie=both)
            handler.mercury_settings("cores")
        self.assertEqual(handler.json.call_args.args, (200, {"cores": []}))
        request = proxy.requests[0]
        self.assertEqual(request["cookie"], self.cookie)
        self.assertEqual(request["host"], HOST)

    def test_mercury_bridge_forwards_the_select_body(self):
        proxy = FakeMercury(status=201, body={"scope": "local", "selected": {"id": SCOPE}})
        self.addCleanup(proxy.close)
        handler = self.handler()
        handler.body = Mock(return_value={"scope": "local", "coreId": SCOPE})
        with patch.dict(os.environ, {"CONTROL_ROOM_MERCURY_PROXY": proxy.url}):
            handler.mercury_settings("select")
        self.assertEqual(handler.json.call_args.args,
                         (201, {"scope": "local", "selected": {"id": SCOPE}}))
        self.assertEqual(json.loads(proxy.requests[0]["body"]), {"scope": "local", "coreId": SCOPE})

    def test_mercury_bridge_passes_a_refusal_through(self):
        proxy = FakeMercury(status=403, body={"error": "not the dashboard"})
        self.addCleanup(proxy.close)
        with patch.dict(os.environ, {"CONTROL_ROOM_MERCURY_PROXY": proxy.url}):
            handler = self.handler()
            handler.mercury_settings("cores")
        self.assertEqual(handler.json.call_args.args, (403, {"error": "not the dashboard"}))

    def test_mercury_bridge_is_502_when_the_proxy_is_down(self):
        with patch.dict(os.environ,
                        {"CONTROL_ROOM_MERCURY_PROXY": f"http://127.0.0.1:{closed_port()}"}):
            handler = self.handler()
            handler.mercury_settings("cores")
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 502)
        self.assertIn("Mercury settings are unavailable", payload["error"])


class HostModeTest(unittest.TestCase):
    """The mode route and the write restrictions it gates."""

    RESTRICTED = (
        ("POST", "/api/personal-ai"),
        ("POST", "/api/minds"),
        ("POST", "/api/minds/switch"),
        ("POST", "/api/minds/restore"),
        ("POST", "/api/minds/delete"),
        ("POST", "/api/core-presets"),
        ("PUT", f"/api/core-presets/{SCOPE}"),
        ("DELETE", f"/api/core-presets/{SCOPE}"),
        ("PUT", f"/api/core-presets/{SCOPE}/delegations"),
        ("POST", "/api/openai-providers"),
        ("PUT", f"/api/openai-providers/{SCOPE}"),
        ("DELETE", f"/api/openai-providers/{SCOPE}"),
        ("POST", "/api/provider-templates"),
        ("DELETE", f"/api/provider-templates/{SCOPE}"),
    )
    ALLOWED_READS = (
        ("GET", "/api/personal-ai"),
        ("GET", "/api/minds"),
        ("GET", "/api/version"),
        ("GET", "/api/core-presets"),
        ("GET", f"/api/core-presets/{SCOPE}"),
        ("GET", "/api/openai-providers"),
        ("GET", "/api/provider-templates"),
    )

    def server(self, dashboard):
        library = Mock()
        library.personal_ai.return_value = {"id": SCOPE, "name": "Vesta"}
        library.legacy_candidates.return_value = []
        library.minds.return_value = []
        presets = Mock()
        presets.list.return_value = []
        presets.lookup.return_value = {"id": SCOPE}
        providers = Mock()
        providers.status.return_value = {"providers": []}
        templates = Mock()
        templates.status.return_value = {"templates": []}
        return SimpleNamespace(personal_dashboard=dashboard, library=library, presets=presets,
                               openai_providers=providers, provider_templates=templates)

    def handler(self, dashboard, command="GET"):
        handler = Handler.__new__(Handler)
        handler.server = self.server(dashboard)
        handler.command = command
        handler.json = Mock()
        handler.body = Mock(return_value={"name": "Vesta"})
        return handler

    def test_host_mode_reports_personal_and_standard(self):
        for dashboard, mode in ((True, "personal"), (False, "standard")):
            handler = self.handler(dashboard)
            self.assertTrue(handler.configuration("/api/host-mode"))
            self.assertEqual(handler.json.call_args.args, (200, {"mode": mode}))

    def test_host_mode_is_get_only(self):
        with self.assertRaises(KeyError):
            self.handler(True, command="POST").configuration("/api/host-mode")

    def test_version_advertises_the_effort_capability(self):
        # What a trusted registry's client needs before it will run a card here:
        # capabilityVersion 1 + effort.policy 1, plus the Codex chat surface this
        # host serves through SimpleChat (chat.codex 1).
        handler = self.handler(False)
        self.assertTrue(handler.configuration("/api/version"))
        self.assertEqual(handler.json.call_args.args,
                         (200, {"capabilities": {"capabilityVersion": 1, "effort": {"policy": 1},
                                                "chat": {"codex": 1}}}))

    def test_version_is_get_only(self):
        with self.assertRaises(KeyError):
            self.handler(False, command="POST").configuration("/api/version")

    def test_personal_host_mode_refuses_the_lifecycle_core_and_provider_writes(self):
        for method, path in self.RESTRICTED:
            handler = self.handler(True, command=method)
            self.assertTrue(handler.configuration(path), (method, path))
            status, payload = handler.json.call_args.args
            self.assertEqual(status, 403, (method, path))
            self.assertIn("personal dashboard", payload["error"])

    def test_personal_host_mode_leaves_reads_open(self):
        for method, path in self.ALLOWED_READS:
            handler = self.handler(True, command=method)
            handler.configuration(path)
            status = handler.json.call_args.args[0]
            self.assertNotEqual(status, 403, (method, path))

    def test_standard_host_mode_leaves_the_writes_unchanged(self):
        # A host with no trusted registry never opts into the mode, even when
        # the attribute was never set at all.
        handler = self.handler(False, command="POST")
        self.assertTrue(handler.configuration("/api/minds"))
        handler.server.library.add_mind.assert_called_once()
        self.assertEqual(handler.json.call_args.args[0], 201)

        bare = Handler.__new__(Handler)
        bare.server = SimpleNamespace(**{k: v for k, v in self.server(False).__dict__.items()
                                         if k != "personal_dashboard"})
        bare.command = "POST"
        bare.json = Mock()
        bare.body = Mock(return_value={"name": "Work"})
        self.assertTrue(bare.configuration("/api/core-presets"))
        bare.server.presets.create.assert_called_once()
        self.assertEqual(bare.json.call_args.args[0], 201)

    def test_personal_ai_rename_is_allowed_on_both_hosts(self):
        renamed = {"id": SCOPE, "name": "Vesta", "readOnly": False, "kind": "personal",
                   "identity": {"id": SCOPE, "name": "Vesta"}}
        for dashboard in (True, False):
            handler = self.handler(dashboard, command="PUT")
            handler.server.library.rename_personal_ai.return_value = renamed
            self.assertTrue(handler.configuration("/api/personal-ai"))
            handler.server.library.rename_personal_ai.assert_called_once_with("Vesta")
            self.assertEqual(handler.json.call_args.args, (200, {"mind": renamed}))


class AgenticCoreTest(unittest.TestCase):
    """The Agentic (Mercury local) core: the read-only route and the IDE binding.

    Mercury owns the selection; the trusted registry owns the definition. A new
    IDE turn in personal mode runs the resolved core whatever the tab still sent,
    and an unset or unavailable core is refused rather than substituted."""

    def pairing(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Pairing.start(tmp.name, 8877)

    def handler(self, dashboard=True, registry=None, command="GET"):
        handler = Handler.__new__(Handler)
        handler.command = command
        handler.json = Mock()
        handler.body = Mock(return_value={})
        handler.server = SimpleNamespace(personal_dashboard=dashboard, pairing=self.pairing(),
                                         core_registry=registry if registry is not None else Mock())
        return handler

    def proxy(self, body, status=200):
        """A loopback Mercury advertising the given /settings/cores body."""
        proxy = FakeMercury(status=status, body=body)
        self.addCleanup(proxy.close)
        patcher = patch.dict(os.environ, {"CONTROL_ROOM_MERCURY_PROXY": proxy.url})
        patcher.start()
        self.addCleanup(patcher.stop)
        return proxy

    @staticmethod
    def cores(local):
        return {"scopes": {"conversation": {"selected_id": None, "cards": []}, "local": local}}

    LOCAL = {"selected_id": "l1", "cards": [{"id": "l1", "name": "Local agent"}]}

    def test_the_route_is_personal_get_only(self):
        with self.assertRaises(KeyError):
            self.handler(dashboard=False).configuration(AGENTIC_CORE_ROUTE)
        with self.assertRaises(KeyError):
            self.handler(command="POST").configuration(AGENTIC_CORE_ROUTE)

    def test_the_route_publishes_the_core_this_host_would_run(self):
        self.proxy(self.cores(self.LOCAL))
        registry = Mock()
        registry.resolve.return_value = {"id": "l1", "name": "Local agent", "cli": "oh-my-pi"}
        handler = self.handler(registry=registry)
        self.assertTrue(handler.configuration(AGENTIC_CORE_ROUTE))
        registry.resolve.assert_called_once_with("l1")
        self.assertEqual(handler.json.call_args.args,
                         (200, {"state": "ready", "core": registry.resolve.return_value, "reason": None}))

    def test_the_route_is_502_when_mercury_is_unreachable(self):
        with patch.dict(os.environ,
                        {"CONTROL_ROOM_MERCURY_PROXY": f"http://127.0.0.1:{closed_port()}"}):
            handler = self.handler()
            self.assertTrue(handler.configuration(AGENTIC_CORE_ROUTE))
        status, payload = handler.json.call_args.args
        self.assertEqual(status, 502)
        self.assertIn("Mercury settings are unavailable", payload["error"])

    def test_the_route_is_502_when_mercury_refuses(self):
        self.proxy({"error": {"type": "mercury_proxy_error", "message": "not the dashboard"}}, status=403)
        handler = self.handler()
        self.assertTrue(handler.configuration(AGENTIC_CORE_ROUTE))
        self.assertEqual(handler.json.call_args.args, (502, {"error": "not the dashboard"}))

    def test_an_unset_core_reads_as_a_clear_refusal(self):
        handler = self.handler()
        state = handler.agentic_core_state(self.cores({"cards": []}))
        self.assertEqual(state["state"], "unset")
        self.assertIsNone(state["core"])
        self.assertIn("No agentic core is selected", state["reason"])

    def test_a_selection_mercury_excludes_names_its_reason(self):
        reason = "provider chatgpt-plan is not available for the local core"
        handler = self.handler()
        state = handler.agentic_core_state(
            self.cores({"selected_id": "l1", "cards": [], "excluded": [{"id": "l1", "reason": reason}]}))
        self.assertEqual(state, {"state": "unavailable", "core": None, "reason": reason})

    def test_a_missing_definition_is_unavailable_not_replaced(self):
        handler = self.handler()
        state = handler.agentic_core_state(self.cores({"selected_id": "gone", "cards": []}))
        self.assertEqual(state["state"], "unavailable")
        self.assertIn("not available on this host", state["reason"])

    def test_a_registry_refusal_is_unavailable_with_its_reason(self):
        registry = Mock()
        registry.resolve.side_effect = InputError("That core is not offered here.")
        handler = self.handler(registry=registry)
        state = handler.agentic_core_state(self.cores(self.LOCAL))
        self.assertEqual(state, {"state": "unavailable", "core": None,
                                 "reason": "That core is not offered here."})

    def test_no_preset_is_produced_without_a_ready_core(self):
        self.proxy(self.cores({"cards": []}))
        handler = self.handler()
        with self.assertRaises(InputError) as raised:
            handler.agentic_preset()
        self.assertIn("No agentic core is selected", str(raised.exception))

    def test_a_new_ide_turn_resolves_the_agentic_core_and_drops_core_fields(self):
        self.proxy(self.cores(self.LOCAL))
        registry = Mock()
        registry.resolve.return_value = {"id": "l1", "cli": "oh-my-pi", "runtimeId": "omp"}
        handler = self.handler(registry=registry)
        data = {"workspaceId": "w1", "runtimeId": "codex", "provider": "chatgpt-plan",
                "model": "gpt-5", "effort": "high", "presetId": "p9", "question": "hi"}
        reference, body = handler.agentic_reference(data, None)
        self.assertEqual(reference, registry.resolve.return_value)
        self.assertEqual(body, {"workspaceId": "w1", "question": "hi"})
        registry.resolve.assert_called_once_with("l1")
        # A follow-up (no resumeFrom) is the same kind of turn: still the Agentic core.
        handler.agentic_reference({"workspaceId": "w1", "conversationId": "c1"}, None)
        self.assertEqual(registry.resolve.call_count, 2)

    def test_a_bound_or_non_workspace_turn_keeps_its_reference(self):
        registry = Mock()
        handler = self.handler(registry=registry)
        bound = {"id": "p9", "cli": "codex"}
        for data, reference in (
            ({"workspaceId": "w1", "resumeFrom": "c1"}, None),
            ({"workspaceId": "w1", "resumeFrom": {"checkpoint": "c1"}}, None),
            ({"workspaceId": None, "runtimeId": "codex"}, None),
            ({"workspaceId": "w1", "runtimeId": "codex"}, bound),
        ):
            self.assertEqual(handler.agentic_reference(dict(data), reference), (reference, data))
        registry.resolve.assert_not_called()


class RenameMindTest(unittest.TestCase):
    """Renaming the active mind preserves its scope id, identity and memories.

    The catalog is built directly (as the host does), so this exercises the
    rename transaction without depending on a Mycelium checkout."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve() / "data"
        self.root.mkdir()
        self.scope = "a" * 32
        self.identity = "b" * 32
        self.library = Library.__new__(Library)
        self.library.catalog = self.root / "control-room.sqlite3"
        with closing(sqlite3.connect(self.library.catalog)) as db, db:
            ensure_catalog(db)
            db.execute("INSERT INTO mycelia (id,name,normalized_name) VALUES (?,?,?)", (self.scope, "Vestia", "vestia"))
            db.execute("INSERT INTO identities VALUES (?,?)", (self.identity, "Vestia"))
            db.execute("INSERT INTO identity_bindings VALUES (?,?)", (self.scope, self.identity))
            db.execute("INSERT INTO personal_ai VALUES (1,?,NULL)", (self.scope,))
        # The mind's memory store, whose bytes the rename must not touch.
        self.store = self.root / f"{self.scope}.sqlite3"
        self.store.write_bytes(b"memories")
        self.library.root = self.root
        self.library._bind_storage()

    def test_rename_personal_ai_preserves_identity_and_mycelium(self):
        before = self.library.personal_ai()
        identity_id = before["identity"]["id"]
        renamed = self.library.rename_personal_ai("Vesta")

        self.assertEqual(renamed["id"], before["id"])
        self.assertEqual(renamed["identity"]["id"], identity_id)
        self.assertEqual(renamed["name"], "Vesta")
        self.assertEqual(renamed["identity"]["name"], "Vesta")
        self.assertEqual(self.library.personal_ai(), renamed)
        # The scope stays bound to the same identity row and the store is intact.
        with closing(sqlite3.connect(self.library.catalog)) as db:
            self.assertEqual(db.execute("SELECT identity FROM identity_bindings WHERE scope=?",
                                        (self.scope,)).fetchone()[0], identity_id)
            self.assertEqual([row[0] for row in db.execute("SELECT id FROM identities")], [identity_id])
        self.assertEqual(self.store.read_bytes(), b"memories")

    def test_rename_personal_ai_validates_the_name(self):
        for bad in ("", "   ", "a/b", "x" * 121):
            with self.assertRaises(InputError):
                self.library.rename_personal_ai(bad)
        self.assertEqual(self.library.personal_ai()["name"], "Vestia")

    def test_rename_personal_ai_requires_a_started_mind(self):
        empty = Library.__new__(Library)
        empty.catalog = self.root / "control-room.sqlite3"
        with closing(sqlite3.connect(empty.catalog)) as db, db:
            db.execute("DELETE FROM personal_ai")
        with self.assertRaises(InputError):
            empty.root = self.root
            empty._bind_storage()
            empty.rename_personal_ai("Vesta")


if __name__ == "__main__":
    unittest.main()

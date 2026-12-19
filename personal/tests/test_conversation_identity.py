"""Host-issued conversation and turn identity over the OMP card transport.

The bridge transports are exercised directly against a fake tool-proxy
endpoint (the only external boundary simulated there). The launch tests drive
the real native route, the real card-runtime resolver and the real
``_launch``; bubblewrap and the ACP child process are the boundaries stubbed.
"""
import hmac
import json
import shutil
import sqlite3
import sys
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import identity_bridge as ib
from acp_runtime import AgentRuntimes, ACPRuntime
from conversations import Conversations
from core_presets import CorePresets
from hashlib import sha256
from host import NATIVE_ROUTE, Handler
from memories import InputError, Library
from memory_access import MemoryAccess
from native_runtime import Runtime, CONVERSATION_PROFILE
from omp_catalog import KEY_ENV
from openai_provider import OpenAICompatible
from simple_chat import SimpleChat

SCOPE = 'a' * 32
OTHER = 'b' * 32
KEY = 'sk-synthetic-endpoint-bearer'
ROUTE = ('main', '4da6b7c3c9d84b1e8b0a2c5d7e9f1a3b')
# The fingerprint of the trusted upstream a routed turn resolves to; the host signs it so the
# tool proxy posts only to that upstream. Here it is the fingerprint of https://api.deepseek.com/v1.
DESTINATION = '12b8deaccc34b32757dbb1497e029da0c2e7b26ffa86b9c926c08cb4692f4508'


def identity_matches(headers, key, mycelium, conversation, turn):
    payload = ib.identity_payload(mycelium, conversation, turn, headers[ib.ISSUED_HEADER],
                                  headers[ib.REGISTRY_HEADER], headers[ib.ENDPOINT_HEADER],
                                  headers[ib.DESTINATION_HEADER])
    return hmac.compare_digest(headers[ib.SIGNATURE_HEADER], ib.identity_signature(key, payload))


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _respond(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.server.requests.append({"method": self.command, "path": self.path,
                                     "headers": dict(self.headers.items()),
                                     "body": self.rfile.read(length)})
        spec = self.server.response
        self.send_response(spec["status"])
        for name, value in spec.get("headers", {}).items():
            self.send_header(name, value)
        chunks = spec.get("chunks")
        if chunks is not None:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        else:
            body = spec.get("body", b"")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    do_POST = _respond
    do_GET = _respond


class _Upstream(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, status=200, *, headers=None, body=b"", chunks=None):
        self.requests = []
        self.response = {"status": status, "headers": headers or {}, "body": body, "chunks": chunks}
        super().__init__(("127.0.0.1", 0), _UpstreamHandler)
        self.worker = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.worker.start()


def call(bridge, path, body, headers=None):
    url = urlsplit(bridge.base_url)
    connection = HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        connection.request("POST", path, body, headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


class BridgeTransport(TestCase):
    """The bridge proves one turn's capability, stamps the identity and relays."""

    def setUp(self):
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for bridge in getattr(self, "bridges", []):
            bridge.close()
        for upstream in getattr(self, "upstreams", []):
            upstream.shutdown()
            upstream.server_close()

    def bridge_for(self, upstream, *, mycelium=SCOPE, conversation="c" * 32, turn="1" * 32, key=KEY):
        bridge = ib.ConversationIdentityBridge(f"http://127.0.0.1:{upstream.server_port}/v1", key,
                                               mycelium=mycelium, conversation=conversation, turn=turn)
        self.bridges = getattr(self, "bridges", []) + [bridge]
        return bridge

    def upstream_for(self, **spec):
        upstream = _Upstream(**spec)
        self.upstreams = getattr(self, "upstreams", []) + [upstream]
        return upstream

    def test_identity_is_signed_and_the_capability_is_stripped(self):
        body = b'{"model":"vendor/exact","messages":[{"role":"user","content":"hi"}]}'
        upstream = self.upstream_for(headers={"Content-Type": "application/json"},
                                     body=b'{"id":"1","choices":[]}')
        bridge = self.bridge_for(upstream)
        status, headers, data = call(bridge, "/v1/chat/completions?stream=1", body, {
            "Authorization": "Bearer " + bridge.capability,
            "Content-Type": "application/json",
            ib.MYCELIUM_HEADER: "0" * 32, ib.CONVERSATION_HEADER: "0" * 32,
            ib.TURN_HEADER: "0" * 32, ib.SIGNATURE_HEADER: "forged",
        })
        self.assertEqual((status, data), (200, b'{"id":"1","choices":[]}'))
        self.assertEqual(headers["Content-Type"], "application/json")
        request = upstream.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions?stream=1")
        self.assertEqual(request["body"], body)
        self.assertEqual(request["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(bridge.capability, json.dumps(request["headers"]))
        self.assertNotIn(bridge.capability.encode(), request["body"])
        self.assertEqual(request["headers"][ib.MYCELIUM_HEADER], SCOPE)
        self.assertEqual(request["headers"][ib.CONVERSATION_HEADER], bridge.conversation)
        self.assertEqual(request["headers"][ib.TURN_HEADER], bridge.turn)
        self.assertTrue(identity_matches(request["headers"], KEY, SCOPE, bridge.conversation, bridge.turn))

    def test_a_missing_or_wrong_capability_is_refused_before_the_upstream(self):
        upstream = self.upstream_for()
        bridge = self.bridge_for(upstream)
        for authorization in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": bridge.capability}):
            status, _, _ = call(bridge, "/v1/chat/completions", b"{}",
                                {"Content-Type": "application/json", **authorization})
            self.assertEqual(status, 401)
        self.assertEqual(upstream.requests, [])

    def test_cross_site_and_mismatched_host_requests_are_refused(self):
        upstream = self.upstream_for()
        bridge = self.bridge_for(upstream)
        base = {"Authorization": "Bearer " + bridge.capability, "Content-Type": "application/json"}
        for extra in ({"Origin": "http://evil"}, {"Sec-Fetch-Site": "cross-site"}, {"Host": "evil.test"}):
            status, _, _ = call(bridge, "/v1/chat/completions", b"{}", {**base, **extra})
            self.assertEqual(status, 403)
        self.assertEqual(upstream.requests, [])

    def test_an_upstream_error_status_and_body_pass_through(self):
        body = b'{"error":{"message":"rejected","code":"rate_limit"}}'
        upstream = self.upstream_for(status=429, headers={"Content-Type": "application/json"}, body=body)
        bridge = self.bridge_for(upstream)
        status, headers, data = call(bridge, "/v1/chat/completions", b"{}",
                                     {"Authorization": "Bearer " + bridge.capability})
        self.assertEqual((status, data), (429, body))
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_a_streamed_response_is_relayed_unchanged(self):
        chunks = [b'data: {"delta":"a"}\n\n', b': keep-alive\n\n', b'data: [DONE]\n\n']
        upstream = self.upstream_for(headers={"Content-Type": "text/event-stream"}, chunks=chunks)
        bridge = self.bridge_for(upstream)
        status, headers, data = call(bridge, "/v1/chat/completions", b"{}",
                                     {"Authorization": "Bearer " + bridge.capability})
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/event-stream")
        self.assertEqual(data, b"".join(chunks))

    def test_a_finished_turn_refuses_further_requests(self):
        upstream = self.upstream_for()
        bridge = self.bridge_for(upstream)
        bridge.close()
        with self.assertRaises(OSError):
            call(bridge, "/v1/chat/completions", b"{}",
                 {"Authorization": "Bearer " + bridge.capability})


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
class ConversationIdentity(TestCase):
    """The real route and launch produce a per-turn, signed, keyless route."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / 'data'
        root.mkdir()
        self.path = root.parent / 'project'
        self.path.mkdir()
        self.providers = OpenAICompatible(root)
        self.endpoint = self.providers.configure({'name': 'Synthetic',
                                                  'baseUrl': 'https://example.invalid/v1',
                                                  'apiKey': KEY})
        self.cards = CorePresets(root, None, None, self.providers)
        library = Library.__new__(Library)
        library.root, library.catalog, library.attachments = root, root / 'catalog.sqlite3', {}
        with closing(sqlite3.connect(library.catalog)) as db, db:
            db.executescript('''
                CREATE TABLE mycelia(id PRIMARY KEY,name,normalized_name);
                CREATE TABLE identities(id PRIMARY KEY,name);
                CREATE TABLE identity_bindings(scope PRIMARY KEY,identity);
                CREATE TABLE personal_ai(singleton PRIMARY KEY,scope,source_scope);
            ''')
            for scope in (SCOPE, OTHER):
                db.execute('INSERT INTO mycelia VALUES (?,?,?)', (scope, scope, scope))
                with closing(sqlite3.connect(root / f'{scope}.sqlite3')) as store, store:
                    store.execute('CREATE TABLE legacy(value)')
                    store.execute('INSERT INTO legacy VALUES (?)', (scope,))
        library.start_personal_ai('Test', source_id=SCOPE)
        library.memory_access = MemoryAccess(library.catalog)
        chats = Conversations(library, root)
        self.addCleanup(chats.close)
        plan = Mock()
        plan.credentials_for_model.return_value = ('synthetic', 'test-account')
        plan.auth.status.return_value = {'planUsage': True, 'account': {'id': 'test-account'}}
        self.codex = Runtime(root, conversations=chats, plan=plan)
        self.codex._command = Mock(return_value='/bin/false')
        self.codex._provider_settings = Mock(return_value=(None, None, None))
        for target, value in [('acp_runtime.discovered', []), ('acp_runtime.executable', Path('/bin/false')),
                              ('acp_runtime.shutil.which', '/bin/false')]:
            mock = patch(target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.agents = AgentRuntimes(root, chats, self.codex, providers=self.providers)
        self.addCleanup(self.agents.close)
        self.handler = Handler.__new__(Handler)
        self.handler.server = SimpleNamespace(presets=self.cards, agents=self.agents, library=library,
                                              openai_providers=self.providers,
                                              conversations=self.agents.conversations,
                                              workspaces=SimpleNamespace(root=Mock(return_value=self.path)))
        library.memories = Mock(return_value=[])
        self.route = NATIVE_ROUTE.fullmatch(f'/api/mycelia/{SCOPE}/native/start')

    def card(self):
        return self.cards.create({'name': 'One', 'endpoint': self.endpoint['id'],
                                  'model': 'vendor/exact', 'cli': 'oh-my-pi'})

    def send(self, card, **changes):
        body = {'workspaceId': None, 'question': 'hello', 'presetId': card['id'],
                'profile': 'conversation', 'rollover': True, 'continuationOwner': 'host'}
        body.update(changes)
        self.handler.command = 'POST'
        self.handler.json = Mock()
        self.handler.body = Mock(return_value=body)
        self.handler.native(self.route, None)
        return self.handler.json.call_args.args

    def turn(self, card, **changes):
        """One finished turn through the real route, its worker against the real
        card runtime (only ``_run`` is stubbed)."""
        with patch.object(ACPRuntime, '_run') as run:
            status, report = self.send(card, **changes)
            agent = self.agents.for_turn(SCOPE, report['sessionId'])
            session = agent._sessions[report['sessionId']]
            session.worker.join(2)
            run.assert_called_once()
            agent._finish_capture(session, 'completed')
            session.status = 'completed'
        self.assertEqual(status, 201)
        return agent, session, report

    def grant(self, chat):
        self.handler.json = Mock()
        self.handler.body = Mock(return_value={'workspaceId': 'project', 'mode': 'write'})
        self.handler.native(NATIVE_ROUTE.fullmatch(f'/api/mycelia/{SCOPE}/native/{chat}/grant'), None)

    def launch(self, agent, session):
        """The real launch, with bubblewrap and the ACP child as the only stubs."""
        with patch('acp_runtime.sandbox_command', return_value=['/bin/true']) as sandbox, \
                patch('acp_runtime.ACPConnection') as connection:
            agent._launch(session, '/bin/false')
        settings = sandbox.call_args.kwargs['settings']
        files = {target: json.loads(Path(source).read_text()) for source, target in settings
                 if str(source).endswith(('.yml', '.json'))}
        return connection.call_args.args[1], files

    def test_a_conversation_turn_mounts_the_bridge_and_withholds_the_key(self):
        card = self.card()
        agent, session, report = self.turn(card)
        self.assertEqual(session.profile, CONVERSATION_PROFILE)
        env, files = self.launch(agent, session)
        bridge = session.identity_bridge
        self.addCleanup(bridge.close)
        self.assertEqual((bridge.mycelium, bridge.conversation, bridge.turn),
                         (SCOPE, report['conversationId'], report['sessionId']))
        provider = files['/profile/.omp/agent/models.yml']['providers'][card['endpoint']]
        self.assertEqual(provider['baseUrl'], bridge.base_url)
        self.assertEqual(provider['apiKey'], ib.CAPABILITY_ENV)
        self.assertEqual(env[ib.CAPABILITY_ENV], bridge.capability)
        key = agent.config['env']['OMP_PROVIDER_KEY']
        self.assertNotIn('OMP_PROVIDER_KEY', env)
        self.assertNotIn(key, env.values())
        self.assertNotIn(key, json.dumps(files['/profile/.omp/agent/models.yml']))

    def test_a_rollover_successor_keeps_the_conversation_and_changes_the_turn(self):
        card = self.card()
        agent, first, report = self.turn(card)
        chat = report['conversationId']
        env, _ = self.launch(agent, first)
        settled = first.identity_bridge
        self.addCleanup(settled.close)
        self.grant(chat)
        _, second, successor = self.turn(card, workspaceId='project', conversationId=chat)
        self.launch(agent, second)
        bridge = second.identity_bridge
        self.addCleanup(bridge.close)
        self.assertEqual((settled.mycelium, bridge.mycelium), (SCOPE, SCOPE))
        self.assertEqual((settled.conversation, bridge.conversation), (chat, chat))
        self.assertNotEqual(settled.turn, bridge.turn)
        self.assertNotEqual(settled.signature, bridge.signature)
        self.assertEqual(bridge.turn, successor['sessionId'])

    def test_an_ordinary_turn_keeps_the_direct_endpoint(self):
        card = self.card()
        config = {key: card[key] for key in ('runtimeId', 'provider', 'model', 'effort')}
        config.update(presetId=card['id'], workspaceId='project')
        runtime, resolved = self.handler.native_configuration(SCOPE, config)
        with patch.object(ACPRuntime, '_run'):
            result = self.agents.start(runtime, SCOPE, 'project', self.path, None, 'test', [], **resolved)
            agent = self.agents.for_turn(SCOPE, result['sessionId'])
            session = agent._sessions[result['sessionId']]
            session.worker.join(2)
            session.status = 'completed'
        self.assertNotEqual(session.profile, CONVERSATION_PROFILE)
        env, files = self.launch(agent, session)
        provider = files['/profile/.omp/agent/models.yml']['providers'][card['endpoint']]
        self.assertEqual(provider['baseUrl'], self.endpoint['baseUrl'])
        self.assertEqual(provider['apiKey'], KEY_ENV)
        self.assertIn(KEY_ENV, env)
        self.assertIsNone(session.identity_bridge)
        self.assertNotIn(ib.CAPABILITY_ENV, env)

    def registry_card(self, base_url):
        """A card resolved from a trusted registry, behind its local proxy."""
        provider = self.providers.configure({'name': 'Mercury Upstream', 'baseUrl': base_url,
                                             'apiKey': KEY})
        return provider['id'], self.agents.card_runtime({
            'id': 'c' * 32, 'name': 'Mercury Agentic', 'endpoint': provider['id'],
            'model': 'qwen4-35b-a3b', 'cli': 'oh-my-pi', 'registry': ROUTE[0],
            'registryEndpoint': ROUTE[1], 'registryDestination': DESTINATION})

    def ide_session(self):
        return SimpleNamespace(profile='ide', conversation='ide-profile', path=str(self.path),
                               workspace=None, grant=None, mycelium=SCOPE, id='turn-ide-1',
                               recall_server=None, rollover_enabled=False, recall_enabled=False,
                               identity_bridge=None)

    def test_an_ide_turn_on_a_registry_card_is_routed_and_withholds_the_key(self):
        # An IDE turn names a workspace, so it is not the conversation profile;
        # it must still be routed whenever its card carries a registry route, or
        # the proxy silently falls back to its own default upstream.
        endpoint, agent = self.registry_card('http://127.0.0.1:8878/v1')
        session = self.ide_session()
        env, files = self.launch(agent, session)
        bridge = session.identity_bridge
        self.addCleanup(bridge.close)
        provider = files['/profile/.omp/agent/models.yml']['providers'][endpoint]
        self.assertEqual(provider['baseUrl'], bridge.base_url)
        self.assertEqual(provider['apiKey'], ib.CAPABILITY_ENV)
        self.assertEqual(env[ib.CAPABILITY_ENV], bridge.capability)
        key = agent.config['env'][KEY_ENV]
        self.assertNotIn(KEY_ENV, env)
        self.assertNotIn(key, env.values())
        self.assertNotIn(key, json.dumps(files['/profile/.omp/agent/models.yml']))
        headers = bridge.identity_headers()
        self.assertEqual((headers[ib.REGISTRY_HEADER], headers[ib.ENDPOINT_HEADER]), ROUTE)
        self.assertEqual(headers[ib.DESTINATION_HEADER], DESTINATION)
        self.assertTrue(identity_matches(headers, KEY, SCOPE, 'ide-profile', 'turn-ide-1'))

    def test_an_ide_turn_on_a_registry_card_behind_a_remote_endpoint_fails_closed(self):
        # A registry card bound to a remote endpoint has no local proxy to route
        # through: the turn fails closed instead of running unrouted.
        _, agent = self.registry_card('https://example.invalid/v1')
        with self.assertRaises(ValueError):
            self.launch(agent, self.ide_session())


class CoreRouteIdentityTest(TestCase):
    """The registry route a turn carries to a local intermediary.

    A card resolved from a trusted core registry keeps its real upstream: the
    local tool proxy is told which registry endpoint the turn belongs to and
    resolves the credentials itself. A remote endpoint is the destination
    itself and is never told an internal id, and a registry card whose route
    cannot be signed fails the turn instead of running unrouted.
    """

    def test_a_route_is_signed_and_covered_by_the_signature(self):
        headers = ib.signed_identity_headers(KEY, mycelium=SCOPE, conversation='conv-1',
                                             turn='turn-1', route=ROUTE, destination=DESTINATION)
        self.assertEqual((headers[ib.REGISTRY_HEADER], headers[ib.ENDPOINT_HEADER]), ROUTE)
        self.assertEqual(headers[ib.DESTINATION_HEADER], DESTINATION)
        self.assertTrue(identity_matches(headers, KEY, SCOPE, 'conv-1', 'turn-1'))
        for name, value in ((ib.ENDPOINT_HEADER, '73cd344b000000000000000000000000'),
                            (ib.DESTINATION_HEADER, 'f' * 64)):
            tampered = dict(headers)
            tampered[name] = value
            self.assertFalse(identity_matches(tampered, KEY, SCOPE, 'conv-1', 'turn-1'))

    def test_a_personal_turn_carries_empty_route_fields(self):
        headers = ib.signed_identity_headers(KEY, mycelium=SCOPE, conversation='conv-1',
                                             turn='turn-1')
        self.assertEqual((headers[ib.REGISTRY_HEADER], headers[ib.ENDPOINT_HEADER]), ('', ''))
        self.assertEqual(headers[ib.DESTINATION_HEADER], '')
        self.assertTrue(identity_matches(headers, KEY, SCOPE, 'conv-1', 'turn-1'))
        with self.assertRaises(ValueError):
            ib.signed_identity_headers(KEY, mycelium=SCOPE, conversation='conv-1',
                                       turn='turn-1', destination=DESTINATION)

    def test_the_wire_vector_is_frozen_across_repositories(self):
        """The exact canonical string and signature the Mercury proxy recomputes.

        The Mercury checkout asserts this same vector in
        ``tests/test_mercury_proxy_identity.py``, so a field reorder, separator or
        version change on either side fails that side's own suite instead of
        surfacing as a proxy 401 on a live turn.
        """
        payload = ib.identity_payload(SCOPE, OTHER, 'turn-1', '1700000000', *ROUTE, DESTINATION)
        self.assertEqual(payload, 'control-room-identity:3:'
                         + ':'.join((SCOPE, OTHER, 'turn-1', '1700000000', *ROUTE, DESTINATION)))
        self.assertEqual(ib.identity_signature('synthetic-endpoint-bearer', payload),
                         'd60bee58ab17bfeb9652672041fb21577257dc0d31b735bf414d99e57a28bdfd')

    def test_an_invalid_route_or_identity_is_refused(self):
        for route in (('main', 'bad id'), ('main', ''), ('', ROUTE[1])):
            with self.assertRaises(ValueError):
                ib.signed_identity_headers(KEY, mycelium=SCOPE, conversation='conv-1',
                                           turn='turn-1', route=route, destination=DESTINATION)
        with self.assertRaises(ValueError):
            ib.signed_identity_headers(KEY, mycelium=SCOPE, conversation='conv 1',
                                       turn='turn-1', route=ROUTE, destination=DESTINATION)

    def test_a_routed_turn_without_a_destination_fingerprint_is_refused(self):
        # A route and its destination are signed together: a routed turn can never be issued
        # without the fingerprint of the upstream the proxy must post it to.
        for destination in ('', None, 'not-hex', 'A' * 64, DESTINATION[:-1]):
            with self.assertRaises(ValueError):
                ib.signed_identity_headers(KEY, mycelium=SCOPE, conversation='conv-1',
                                           turn='turn-1', route=ROUTE, destination=destination)

    def test_a_route_is_carried_only_to_a_loopback_endpoint(self):
        card = {'registry': 'main', 'registryEndpoint': ROUTE[1]}
        self.assertEqual(ib.turn_route('http://127.0.0.1:8878/v1', card), ROUTE)
        self.assertEqual(ib.turn_route('http://localhost:8878/v1', card), ROUTE)
        # A registry card resolved against a remote endpoint has no local intermediary to carry
        # its identity, so the turn fails closed instead of running unproxied and unauthenticated.
        with self.assertRaises(ValueError):
            ib.turn_route('https://api.deepseek.com/v1', card)
        self.assertIsNone(ib.turn_route('http://127.0.0.1:8878/v1', {'endpoint': '40821a67'}))
        self.assertIsNone(ib.card_route({'registry': 'main', 'registryEndpoint': 'bad id'}))
        self.assertIsNone(ib.card_route({'registry': 'main'}))

    def test_the_bridge_presents_the_route_it_was_given(self):
        bridge = ib.ConversationIdentityBridge('http://127.0.0.1:8878/v1', KEY, mycelium=SCOPE,
                                               conversation='conv-1', turn='turn-1', route=ROUTE,
                                               destination=DESTINATION)
        try:
            headers = bridge.identity_headers()
            self.assertEqual((headers[ib.REGISTRY_HEADER], headers[ib.ENDPOINT_HEADER]), ROUTE)
            self.assertEqual(headers[ib.DESTINATION_HEADER], DESTINATION)
            self.assertTrue(identity_matches(headers, KEY, SCOPE, 'conv-1', 'turn-1'))
        finally:
            bridge.close()

    def test_a_registry_card_behind_a_local_proxy_fails_closed(self):
        session = SimpleNamespace(mycelium=SCOPE, conversation='conv-1', id='turn-1',
                                  identity_bridge=None)
        card = {'endpoint': 'http://127.0.0.1:8878/v1', 'env': {},
                'registry': 'main', 'registryEndpoint': ROUTE[1],
                'registryDestination': DESTINATION}
        with self.assertRaises(ValueError):
            ACPRuntime._identity_bridge(SimpleNamespace(config=dict(card)), session, [], {})
        card['env'] = {KEY_ENV: KEY}
        with self.assertRaises(ValueError):
            ACPRuntime._identity_bridge(SimpleNamespace(config=dict(card)), session, [], {})
        # A registry card bound to a remote endpoint cannot carry an identity at all: no local
        # proxy to route through, so the turn fails closed rather than running unrouted.
        direct = dict(card, endpoint='https://api.deepseek.com/v1')
        with self.assertRaises(ValueError):
            ACPRuntime._identity_bridge(SimpleNamespace(config=direct), session, [], {})
        self.assertIsNone(ACPRuntime._identity_bridge(
            SimpleNamespace(config={'endpoint': 'http://127.0.0.1:8878/v1', 'env': {}}),
            session, [], {}))

    def test_the_host_chat_path_signs_the_route_for_a_registry_card(self):
        preset = {'registry': 'main', 'registryEndpoint': ROUTE[1], 'endpoint': '40821a67',
                  'registryDestination': DESTINATION}
        headers = SimpleChat._route_headers(None, preset, 'http://127.0.0.1:8878/v1', KEY, SCOPE,
                                            'conv-1', 'turn-1')
        self.assertEqual((headers[ib.REGISTRY_HEADER], headers[ib.ENDPOINT_HEADER]), ROUTE)
        self.assertEqual(headers[ib.DESTINATION_HEADER], DESTINATION)
        self.assertTrue(identity_matches(headers, KEY, SCOPE, 'conv-1', 'turn-1'))
        self.assertIsNone(SimpleChat._route_headers(None, {'endpoint': '40821a67'},
                                                    'http://127.0.0.1:8878/v1', KEY, SCOPE,
                                                    'conv-1', 'turn-1'))
        # A registry card against a remote endpoint, or one whose destination was not bound,
        # fails the turn rather than running on the proxy's default upstream.
        for bad in (dict(preset, registryDestination=None), preset):
            base = 'https://openrouter.ai/api/v1' if bad is preset else 'http://127.0.0.1:8878/v1'
            with self.assertRaises(InputError):
                SimpleChat._route_headers(None, bad, base, KEY, SCOPE, 'conv-1', 'turn-1')

    def test_a_conversation_id_outside_the_grammar_is_hashed_not_dropped(self):
        preset = {'registry': 'main', 'registryEndpoint': ROUTE[1],
                  'registryDestination': DESTINATION}
        headers = SimpleChat._route_headers(None, preset, 'http://127.0.0.1:8878/v1', KEY, SCOPE,
                                            'a thread with spaces', 'turn-1')
        self.assertEqual(headers[ib.CONVERSATION_HEADER], sha256(b'a thread with spaces').hexdigest())
        self.assertTrue(identity_matches(headers, KEY, SCOPE,
                                         sha256(b'a thread with spaces').hexdigest(), 'turn-1'))

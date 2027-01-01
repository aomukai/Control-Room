"""Synthetic workspace bindings. No CLI, home settings, account or network."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import shutil
import sqlite3
from tests.support import legacy_schema
import sys
from contextlib import closing
from email.message import Message
from memories import InputError, Library, ensure_catalog
from conversations import Conversations

SCOPE = 'a' * 32
OTHER = 'b' * 32

from acp_runtime import AgentRuntimes, ACPRuntime
from core_presets import CorePresets
from host import NATIVE_ROUTE, Handler
from memory_access import MemoryAccess
from native_runtime import Runtime, _Session
from openai_provider import OpenAICompatible


class WorkspaceCards(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / 'data'
        root.mkdir()
        self.path = root.parent / 'project'
        self.path.mkdir()
        self.providers = OpenAICompatible(root)
        self.endpoint = self.providers.configure({'name': 'Synthetic', 'baseUrl': 'https://example.invalid/v1'})
        self.cards = CorePresets(root, None, None, self.providers)
        self.plan = Mock()
        self.plan.credentials_for_model.return_value = ('synthetic', 'test-account')
        self.plan.auth.status.return_value = {'planUsage': True, 'account': {'id': 'test-account'}}
        library = Library.__new__(Library)
        library.root, library.catalog, library.attachments = root, root / 'catalog.sqlite3', {}
        with closing(sqlite3.connect(library.catalog)) as db, db:
            ensure_catalog(db)
            for scope in (SCOPE, OTHER):
                db.execute('INSERT INTO mycelia (id,name,normalized_name) VALUES (?,?,?)', (scope, scope, scope))
                with closing(sqlite3.connect(root / f'{scope}.sqlite3')) as store, store:
                    legacy_schema(library, store)
                    store.execute('CREATE TABLE legacy(value)')
                    store.execute('INSERT INTO legacy VALUES (?)', (scope,))
        library._bind_storage()
        library.start_personal_ai('Test', source_id=SCOPE)
        self.access = library.memory_access = MemoryAccess(library.catalog)
        chats = Conversations(library, root)
        self.addCleanup(chats.close)
        self.codex = Runtime(root, conversations=chats, plan=self.plan)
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
                                              openai_providers=self.providers)

    def api(self, method, key='', **body):
        self.handler.command = method
        self.handler.body = Mock(return_value=body)
        self.handler.json = Mock()
        self.handler.configuration('/api/core-presets' + ('/' + key if key else ''))
        return self.handler.json.call_args.args[1]

    def seal(self, card):
        self.handler.command = 'PUT'
        self.handler.body = Mock(return_value={})
        self.handler.json = Mock()
        self.handler.configuration(f"/api/core-presets/{card['id']}/seal")
        return self.handler.json.call_args.args[1]

    def unseal(self, card):
        self.handler.command = 'PUT'
        self.handler.body = Mock(return_value={})
        self.handler.json = Mock()
        self.handler.configuration(f"/api/core-presets/{card['id']}/unseal")
        return self.handler.json.call_args.args[1]

    def card(self, name='One', cli='oh-my-pi'):
        return self.cards.create({'name': name, 'endpoint': self.endpoint['id'], 'model': 'vendor/exact', 'cli': cli})

    def route(self, card, **changes):
        data = {key: card[key] for key in ('runtimeId', 'provider', 'model', 'effort')}
        data.update(presetId=card['id'], workspaceId='project')
        return self.handler.native_configuration(SCOPE, {**data, **changes})

    def start(self, card, runtime_class):
        runtime, config = self.route(card)
        with patch.object(runtime_class, '_run') as run:
            result = self.agents.start(runtime, SCOPE, 'project', self.path, None, 'test', [], **config)
            agent = self.agents.for_turn(SCOPE, result['sessionId'])
            session = agent._sessions[result['sessionId']]
            session.worker.join(2)
            run.assert_called_once()
            session.status = 'completed'
        rows = self.agents.history(runtime, SCOPE, 'project', self.path, **config)
        self.assertEqual([row['id'] for row in rows], [result['conversationId']])
        return agent, session

    def test_sealed_effort_reaches_workspace_runtime(self):
        self.cards.plan = self.plan
        self.plan.cached_model.return_value = {"reasoningEfforts": ["low", "high"]}
        for cli, endpoint, runtime, effort in [("codex", None, Runtime, "low"),
                                              ("oh-my-pi", "chatgpt-plan", ACPRuntime, "high")]:
            with self.subTest(cli=cli):
                card = self.api("POST", name=cli, model="plan-test", cli=cli, endpoint=endpoint, effort=effort)
                # A new card is editable, effort included; sealing freezes it, and a
                # sealed card's effort can only change by unsealing or cloning.
                self.assertEqual(card["effort"], effort)
                card = self.seal(card)
                with self.assertRaisesRegex(ValueError, "sealed"):
                    self.api("PUT", card["id"], effort=None)
                with self.assertRaisesRegex(ValueError, "changed"):
                    self.route(card, effort=None)
                agent, session = self.start(card, runtime)
                self.assertEqual(session.effort, effort)
                self.assertEqual(session.resume["core_preset"]["effort"], effort)
                self.assertEqual(session.resume["effort"], effort)
                self.assertEqual(agent._execution_metadata(session.provider, session.model, effort)["effort"], effort)

    def test_pi_endpoint_binding(self):
        (self.path / 'node').touch()
        for name, script in [('pi-acp', 'pkg/pi-acp/dist/index.js'),
                             ('pi', 'pkg/pi-coding-agent/dist/bundle/cli.js')]:
            target = self.path / script
            target.parent.mkdir(parents=True)
            target.touch()
            (self.path / name).symlink_to(target)
        self.agents.custom.rows['vanilla-pi'] = {'id': 'vanilla-pi', 'name': 'Pi', 'args': [], 'command': str(self.path / 'pi-acp')}
        card = self.cards.create({'name': 'Reader', 'endpoint': self.endpoint['id'],
                                  'model': 'reader', 'cli': 'vanilla-pi', 'contextWindow': 131072})
        self.cards.configure(card['id'], {'cli': 'oh-my-pi'})
        self.assertEqual(self.cards.get(card['id'])['harness'], 'oh-my-pi')
        card = self.cards.configure(card['id'], {'cli': 'vanilla-pi'})
        agent, session = self.start(card, ACPRuntime)
        self.assertTrue(agent._runtime_id.startswith('vanilla-pi-'))
        self.assertEqual(session.provider, 'configured')
        source = next(path for path, target in agent.config['settings'] if target.endswith('models.json'))
        provider = json.loads(source.read_text())['providers'][card['endpoint']]
        self.assertEqual(provider['baseUrl'], 'https://example.invalid/v1')
        self.assertEqual(provider['models'][0]['contextWindow'], 131072)
        self.assertEqual(provider['models'][0]['id'], 'reader')

    def test_card_effort_starts_on_the_card_runtime(self):
        # A card-resolved OMP runtime reads its endpoint, model and effort from
        # the generated profile; an explicit per-card effort must not be mistaken
        # for a provider override on the CLI's configured route and rejected.
        card = self.cards.create({'name': 'Effort', 'endpoint': self.endpoint['id'],
                                  'model': 'vendor/exact', 'cli': 'oh-my-pi', 'effort': 'high'})
        self.assertEqual(card['effort'], 'high')
        agent, session = self.start(card, ACPRuntime)
        self.assertIsNot(agent, self.codex)
        self.assertTrue(agent._runtime_id.startswith('omp-card-'))
        self.assertEqual((session.provider, session.model), ('configured', None))
        self.assertEqual(session.effort, 'high')
        self.assertEqual(session.resume['core_preset']['effort'], 'high')
        self.assertEqual(session.resume['effort'], 'high')

    def test_unseal_route_reopens_a_sealed_card(self):
        card = self.cards.create({'name': 'Reopen', 'endpoint': self.endpoint['id'], 'model': 'vendor/exact'})
        self.assertIsNotNone(self.seal(card)['sealedAt'])
        reopened = self.unseal(card)
        self.assertIsNone(reopened['sealedAt'])
        self.assertIsNone(reopened['sealOrigin'])
        # The ordinary save route accepts a frozen field again once reopened.
        self.assertEqual(self.api('PUT', card['id'], model='vendor/other')['model'], 'vendor/other')
        # Unseal answers only PUT; another method is an unknown write route.
        self.handler.command = 'GET'
        self.handler.json = Mock()
        with self.assertRaises(KeyError):
            self.handler.configuration(f"/api/core-presets/{card['id']}/unseal")

    def test_omp_plan(self):
        card = self.cards.create({'name':'Plan OMP', 'endpoint':'chatgpt-plan', 'cli':'oh-my-pi', 'model':'plan-test'})
        self.assertEqual(card['provider'], 'chatgpt-plan')
        self.assertEqual(self.handler._memory_destination(card, card['id']), ('openai', 'OpenAI'))
        with self.assertRaises(ValueError):
            self.route(card, runtimeId='chatgpt-plan')
        agent, session = self.start(card, ACPRuntime)
        self.assertIsNot(agent, self.codex)
        self.plan.credentials_for_model.assert_called_once_with('plan-test')
        self.assertEqual((session.provider, session.model), ('chatgpt-plan', 'plan-test'))

    def test_subscription_omp_clone_archive_and_rename_api(self):
        parent = self.api('POST', name='Subscription', endpoint='chatgpt-plan', cli='oh-my-pi', model='plan-test')
        renamed = self.api('PUT', parent['id'], name='Changed')
        self.assertEqual(renamed['name'], 'Changed')
        self.assertEqual((renamed['endpoint'], renamed['model'], renamed['cli']),
                         (parent['endpoint'], parent['model'], parent['cli']))
        sealed = self.seal(renamed)
        self.assertIsNotNone(sealed['sealedAt'])
        with self.assertRaises(ValueError):
            self.api('PUT', parent['id'], model='other-model')
        child = self.api('POST', parentId=parent['id'], name='Copy')
        self.assertEqual(child['runtimeId'], 'chatgpt-plan-omp')
        self.assertEqual(child['parentId'], parent['id'])
        self.api('DELETE', parent['id'])
        self.assertEqual(self.api('GET', parent['id']), {**sealed, 'archived': True})
        self.assertEqual(self.api('GET')['presets'], [child])
        with self.assertRaises(ValueError):
            self.route(parent)
        _, config = self.route(child)
        self.assertEqual((config['provider'], config['model']), ('chatgpt-plan', 'plan-test'))

    def test_card_limits_persist_in_place_and_clone_inherits_them(self):
        card = self.card(name='Limits')
        updated = self.api('PUT', card['id'], contextWindow=65536, maxTokens=2048)
        self.assertEqual((updated['contextWindow'], updated['maxTokens']), (65536, 2048))
        self.assertEqual((updated['endpoint'], updated['model']), (card['endpoint'], card['model']))
        cleared = self.api('PUT', card['id'], contextWindow=None, maxTokens='')
        self.assertEqual((cleared['contextWindow'], cleared['maxTokens']), (None, None))
        self.api('PUT', card['id'], contextWindow=65536, maxTokens=2048)
        self.seal(card)
        with self.assertRaises(ValueError):
            self.api('PUT', card['id'], model='other-model')
        # A sealed card is frozen but for its name, limits included; clone to change them.
        with self.assertRaises(ValueError) as sealed:
            self.api('PUT', card['id'], contextWindow=None, maxTokens='')
        self.assertIn('sealed', str(sealed.exception))
        clone = self.api('POST', parentId=card['id'], name='Limits copy')
        self.assertEqual((clone['contextWindow'], clone['maxTokens']), (65536, 2048))
        recloned = self.api('PUT', clone['id'], contextWindow=32768, maxTokens=1024)
        self.assertEqual((recloned['contextWindow'], recloned['maxTokens']), (32768, 1024))
        self.assertEqual(self.api('GET', card['id'])['contextWindow'], 65536)
        created = self.api('POST', name='With limits', contextWindow=32768, maxTokens=1024)
        self.assertEqual((created['contextWindow'], created['maxTokens']), (32768, 1024))

    def test_card_names_scope_to_active_cards_and_rename_is_name_only(self):
        card = self.card(name='Duplicated')
        self.api('DELETE', card['id'])
        clone = self.api('POST', name='Duplicated')
        self.assertEqual((clone['name'], clone['archived']), ('Duplicated', False))
        with self.assertRaises(ValueError):
            self.api('POST', name='duplicated')
        renamed = self.api('PUT', clone['id'], name='Renamed')
        self.assertEqual(renamed['name'], 'Renamed')
        self.seal(clone)
        with self.assertRaises(ValueError) as sealed:
            self.api('PUT', clone['id'], internet=False)
        self.assertIn('sealed', str(sealed.exception))

    def test_plan_uses_exact_model_and_subscription(self):
        card = self.cards.create({'name': 'Plan', 'cli': 'codex', 'model': 'plan-test'})
        self.assertEqual(card['runtimeId'], 'chatgpt-plan')
        agent, session = self.start(card, Runtime)
        self.assertIs(agent, self.codex)
        self.plan.credentials_for_model.assert_called_once_with('plan-test')
        self.assertEqual((session.provider, session.model), ('chatgpt-plan', 'plan-test'))
        with self.assertRaises(ValueError):
            self.route(card, workspaceId=None)

    def test_endpoint_profile_not_harness_default(self):
        card = self.card(cli='omp-model-' + 'a' * 24)
        agent, _ = self.start(card, ACPRuntime)
        self.assertIsNone(agent.workbench)
        files = {path.name: json.loads(path.read_text()) for path, _ in agent.config['settings']}
        provider = files['models.yml']['providers'][card['endpoint']]
        self.assertEqual(provider['baseUrl'], self.endpoint['baseUrl'])
        self.assertEqual([m['id'] for m in provider['models']], [card['model']])
        self.assertEqual(set(files['config.yml']['modelRoles'].values()), {card['endpoint'] + '/' + card['model']})
        self.assertNotIn(agent._runtime_id, self.agents.catalog)
        with self.assertRaises(ValueError):
            self.agents.history(agent._runtime_id, SCOPE, 'project', self.path)

    def test_codex_card_binds_its_own_endpoint_and_level(self):
        # A card naming the Codex harness runs on a native Codex runtime bound to
        # the card's own loopback endpoint, model and level — not on the default
        # runtime and not from the host environment.
        local = self.providers.configure({'name': 'Local', 'baseUrl': 'http://127.0.0.1:18081/v1',
                                          'apiKey': 'strata-proxy', 'models': ['vendor/exact']})
        card = self.cards.create({'name': 'Local', 'endpoint': local['id'], 'model': 'vendor/exact',
                                  'cli': 'codex', 'effort': 'high'})
        self.assertEqual((card['harness'], card['provider']), ('codex', 'openai-compatible'))
        runtime, config = self.route(card)
        agent = self.agents.card_items[runtime]
        self.assertIsInstance(agent, Runtime)
        self.assertIsNot(agent, self.codex)
        self.assertTrue(runtime.startswith('codex-card-'))
        self.assertEqual(agent._provider_settings(), ('http://127.0.0.1:18081/v1', 'vendor/exact', 'high'))
        self.assertEqual(agent._binding_key, 'strata-proxy')
        self.assertEqual((config['provider'], config['model'], config['effort']), ('configured', None, 'high'))
        # The projection reports the endpoint as its runtimeId, not the runtime's
        # own id; a bound runtime owns endpoint, model and level, so its pinned
        # effort is taken as-is rather than matched field-for-field.
        self.assertEqual(agent._selected_effort('configured', None, 'high', card), 'high')
        # The same card resolves to the same bound runtime on every lookup.
        self.assertIs(self.agents.card_items[runtime], agent)
        # A non-loopback endpoint is refused, never silently run remotely.
        remote = self.providers.configure({'name': 'Remote', 'baseUrl': 'https://example.invalid/v1'})
        with self.assertRaises(ValueError):
            self.route(self.cards.create({'name': 'Remote', 'endpoint': remote['id'],
                                          'model': 'vendor/exact', 'cli': 'codex'}))

    def test_codex_card_launch_keeps_its_key_out_of_argv(self):
        local = self.providers.configure({'name': 'Local', 'baseUrl': 'http://127.0.0.1:18081/v1',
                                          'apiKey': 'strata-proxy', 'models': ['vendor/exact']})
        card = self.cards.create({'name': 'Local', 'endpoint': local['id'], 'model': 'vendor/exact',
                                  'cli': 'codex', 'effort': 'high'})
        agent = self.agents.card_runtime(card)
        session = _Session('turn', SCOPE, 'project', str(self.path), 'c' * 32, None,
                           provider='configured', model='vendor/exact', effort='high')
        server = Mock()
        with patch('native_runtime._AppServer', return_value=server) as launch, \
                patch('native_runtime.sandbox_command', return_value=['/bin/true', 'app-server']), \
                patch('native_runtime.mcp_server', return_value=None), \
                patch('native_runtime.agent_stderr.capture', return_value=None), \
                patch.object(Path, 'home', return_value=self.path):
            self.assertIs(agent._launch(session, '/bin/true'), server)
        args, env = launch.call_args.args
        self.assertEqual(env['CONTROL_ROOM_CODEX_LOCAL_KEY'], 'strata-proxy')
        self.assertIn('model_provider="control_room_local"', args)
        self.assertIn('model_providers.control_room_local={ name="Control Room localhost", '
                      'base_url="http://127.0.0.1:18081/v1", wire_api="responses", '
                      'requires_openai_auth=false, env_key="CONTROL_ROOM_CODEX_LOCAL_KEY" }', args)
        self.assertNotIn('strata-proxy', args)
        self.assertIn('model="vendor/exact"', args)
        self.assertIn('model_reasoning_effort="high"', args)

    def test_card_consent_isolated_and_destination_bound(self):
        first, second = self.card(), self.card('Two')
        self.handler.body = Mock(return_value={'presetId': first['id']})
        self.handler.json = Mock()
        self.handler.memory_access('check')
        key = self.handler.json.call_args.args[1]['destination']
        self.access.remember(first['id'], key)
        agent = self.agents.card_runtime(first)
        agent._conversations = SimpleNamespace(library=self.handler.server.library)
        self.assertEqual(agent._recall_destination({'id': 'mind'}, 'configured', first), key)
        self.assertIsNone(agent._recall_destination({'id': 'mind'}, 'configured', second))
        self.providers.configure({'id': first['endpoint'], 'name': 'Changed', 'baseUrl': 'https://other.invalid/v1'})
        self.assertNotEqual(self.agents.card_runtime(first).memory_destination('configured')[0], key)

    def test_only_adopted_store_can_route(self):
        handler = self.handler
        handler.server.expected_host = 'localhost'
        handler.server.auth_route = handler.server.conversation_route = Mock(return_value=False)
        handler.headers = Message()
        handler.headers['Host'] = 'localhost'
        handler.command = 'POST'
        handler.authenticated = Mock(return_value=True)
        handler.configuration = Mock(return_value=False)
        handler.native = Mock()
        handler.path = f'/api/mycelia/{OTHER}/native/history'
        with self.assertRaises(KeyError):
            handler.dispatch()
        handler.native.assert_not_called()
        handler.path = f'/api/mycelia/{SCOPE}/native/history'
        handler.dispatch()
        handler.native.assert_called_once()

    def test_card_vision_follows_the_provider_store(self):
        provider = self.endpoint['id']
        self.providers.configure({'id': provider, 'name': 'Synthetic', 'baseUrl': 'https://example.invalid/v1',
                                  'models': ['vendor/exact', 'vendor/text'],
                                  'vision': {'vendor/exact': True, 'vendor/text': False}})
        sees = self.cards.create({'name': 'Sees', 'endpoint': provider, 'model': 'vendor/exact', 'cli': 'oh-my-pi'})
        blind = self.cards.create({'name': 'Blind', 'endpoint': provider, 'model': 'vendor/text', 'cli': 'oh-my-pi'})
        for card, expected in ((sees, True), (blind, False)):
            self.assertIs(self.cards.lookup(card['id'])['vision'], expected)
            self.assertIs(self.agents.card_runtime(card).config['vision'], expected)
        rows = {row['model']: row for row in self.agents.choices(refresh=True)
                if row['id'].startswith('omp-model-')}
        self.assertIs(rows['vendor/exact']['vision'], True)
        self.assertIs(rows['vendor/text']['vision'], False)

    def test_provider_routes_expose_card_models_for_a_conversation_only_chat(self):
        provider = self.endpoint['id']
        self.cards.create({'name': 'Chat only', 'endpoint': provider, 'model': 'vendor/chat'})
        self.handler.command = 'GET'
        self.handler.json = Mock()
        self.handler.configuration('/api/openai-providers')
        status = self.handler.json.call_args.args[1]
        self.assertEqual(status['providers'][0]['chatModels'], ['vendor/chat'])
        # The card reads images once the operator says so, though the provider declares no
        # agent-runtime model for it.
        self.providers.configure({'id': provider, 'name': 'Synthetic', 'baseUrl': 'https://example.invalid/v1',
                                  'models': [], 'vision': {'vendor/chat': True}})
        self.assertIs(self.cards.list()[0]['vision'], True)

    def test_detection_route_records_a_card_model_the_provider_never_declared(self):
        provider = self.endpoint['id']
        self.cards.create({'name': 'Chat only', 'endpoint': provider, 'model': 'vendor/chat'})
        rows = [{'id': 'vendor/chat', 'name': 'Chat', 'vision': True}]
        with patch.object(self.providers, '_discover_catalog', return_value=rows):
            self.handler.command = 'GET'
            self.handler.json = Mock()
            self.handler.configuration(f'/api/openai-providers/{provider}/models')
        self.assertEqual(self.handler.json.call_args.args[1], {'models': rows})
        self.assertEqual(self.providers.get(provider)['detected_vision'], {'vendor/chat': True})
        self.assertIs(self.cards.list()[0]['vision'], True)

    def test_native_start_negotiates_continuation_ownership(self):
        card = self.card()
        handler = self.handler
        handler.server.workspaces = SimpleNamespace(root=Mock(return_value=self.path))
        handler.command = 'POST'
        handler.json = Mock()
        handler.server.library.memories = Mock(return_value=[])
        start = handler.server.agents.start = Mock(return_value={'sessionId': '1' * 32})
        match = NATIVE_ROUTE.fullmatch(f'/api/mycelia/{SCOPE}/native/start')
        body = {key: card[key] for key in ('runtimeId', 'provider', 'model', 'effort')}
        body.update(workspaceId='project', presetId=card['id'], question='test')
        handler.body = Mock(return_value={**body, 'rollover': True, 'continuationOwner': 'caller'})
        handler.native(match, None)
        self.assertEqual((handler.json.call_args.args[0], start.call_args.kwargs['rollover'],
                          start.call_args.kwargs['continuation_owner']), (201, True, 'caller'))
        # A turn that asks for no checkpoint has no continuation to own, and an
        # unknown owner is refused rather than defaulting to the host.
        for changes in ({'rollover': True, 'continuationOwner': 'mercury'}, {'continuationOwner': 'caller'}):
            handler.body = Mock(return_value={**body, **changes})
            with self.assertRaises(InputError):
                handler.native(match, None)
        start.assert_called_once()

    def test_fail_closed(self):
        card = self.card()
        for changes in ({'runtimeId': 'oh-my-pi'}, {'model': 'other'}, {'workspaceId': None}, {'provider': 'configured'}):
            with self.assertRaises(ValueError):
                self.route(card, **changes)
        for cli in (None, 'codex', 'custom'):
            with self.assertRaises(ValueError):
                self.route(self.card(str(cli), cli))
        with patch('acp_runtime.executable', return_value=None), self.assertRaises(ValueError):
            self.route(card)
        self.providers.remove(card['endpoint'])
        with self.assertRaises(ValueError):
            self.route(card)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bwrap"), "requires Linux Bubblewrap")
class ConversationCardStart(WorkspaceCards):
    """A saved endpoint/model card is the only route Mercury's scopeless
    conversation has to a model.

    Mercury starts a conversation with ``workspaceId: null`` (no grant yet) and
    no CLI fields, so the host must resolve the card's own ACP runtime and
    endpoint from the preset — never fall back to a CLI's configured provider.
    The durable conversation stays scopeless; a later grant adds an execution
    scope to the same conversation without replacing it.
    """

    def setUp(self):
        super().setUp()
        self.handler.server.conversations = self.agents.conversations
        self.handler.server.workspaces = SimpleNamespace(root=Mock(return_value=self.path))
        # This mind has no identity, so the host would look memories up for a
        # scopeless turn; the store's peripheral lookup is not the subject here.
        self.handler.server.library.memories = Mock(return_value=[])
        self.start_route = NATIVE_ROUTE.fullmatch(f'/api/mycelia/{SCOPE}/native/start')

    def conversation(self, card, **changes):
        """Mercury's own start body: scopeless, host-owned, card preset."""
        body = {'workspaceId': None, 'question': 'hello', 'presetId': card['id'],
                'profile': 'conversation', 'rollover': True, 'continuationOwner': 'host'}
        body.update(changes)
        return body

    def send(self, card, **changes):
        handler = self.handler
        handler.command = 'POST'
        handler.json = Mock()
        handler.body = Mock(return_value=self.conversation(card, **changes))
        handler.native(self.start_route, None)
        return handler.json.call_args.args

    def started(self, card, **changes):
        """Send a conversation turn through the real route and finish its worker
        against the card's ACP runtime (the child boundary is patched, never the
        runtime selection)."""
        with patch.object(ACPRuntime, '_run') as run:
            status, report = self.send(card, **changes)
            agent = self.agents.for_turn(SCOPE, report['sessionId'])
            session = agent._sessions[report['sessionId']]
            session.worker.join(2)
            run.assert_called_once()
            # The stubbed worker never reached its tail, so publish the terminal
            # turn row the store's running-turn guard needs before another turn.
            agent._finish_capture(session, 'completed')
            session.status = 'completed'
        return status, report, agent, session

    def grant(self, chat, workspace='project', mode='write'):
        handler = self.handler
        handler.command = 'POST'
        handler.json = Mock()
        handler.body = Mock(return_value={'workspaceId': workspace, 'mode': mode})
        handler.native(NATIVE_ROUTE.fullmatch(f'/api/mycelia/{SCOPE}/native/{chat}/grant'), None)
        return handler.json.call_args.args

    def provenance(self, chat, turn):
        return {item['id']: item for item in self.agents.conversations.read(SCOPE, chat)['turns']}[turn]['provenance']

    def profile_of(self, agent, chat):
        with agent._conversation_db() as db:
            rows = db.execute('SELECT mycelium, workspace, path, thread_id, profile FROM conversations '
                              'WHERE id=?', (chat,)).fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def files_of(self, agent):
        return {path.name: json.loads(path.read_text()) for path, _ in agent.config['settings']}

    def test_a_scopeless_conversation_starts_on_the_card_without_a_grant(self):
        card = self.card()
        status, report, agent, session = self.started(card)
        self.assertEqual(status, 201)
        self.assertIs(agent, self.agents.card_runtime(card))
        self.assertIsNone(agent.workbench)
        self.assertEqual((session.provider, session.model), ('configured', None))
        self.assertEqual(session.conversation, report['conversationId'])
        # Admission alone grants nothing: the conversation has no execution path.
        self.assertIsNone(self.agents.conversations.grant(SCOPE, report['conversationId']))

    def test_the_card_endpoint_and_model_are_the_conversation_route(self):
        card = self.card()
        _, report, agent, session = self.started(card)
        files = self.files_of(agent)
        provider = files['models.yml']['providers'][card['endpoint']]
        self.assertEqual(provider['baseUrl'], self.endpoint['baseUrl'])
        self.assertEqual([m['id'] for m in provider['models']], [card['model']])
        self.assertEqual(set(files['config.yml']['modelRoles'].values()),
                         {card['endpoint'] + '/' + card['model']})
        provenance = self.provenance(report['conversationId'], report['sessionId'])
        self.assertEqual(provenance['runtime'], agent._runtime_id)
        self.assertEqual(provenance['provider'], 'configured')
        self.assertEqual(provenance['model'], card['model'])
        self.assertEqual(provenance['modelProvider'], 'Synthetic')
        # The card profile stays out of the manually selectable registry, so no
        # CLI default (omp/oh-my-pi/omp-model) could have supplied the route.
        self.assertTrue(agent._runtime_id.startswith('omp-card-'))
        self.assertNotIn(agent._runtime_id, self.agents.catalog)
        self.assertEqual(session.thread_id, None)

    def test_a_loopback_tool_proxy_endpoint_is_the_conversation_route(self):
        proxy = self.providers.configure({'name': 'Tool proxy', 'baseUrl': 'http://127.0.0.1:8878/v1'})
        card = self.cards.create({'name': 'Proxy', 'endpoint': proxy['id'], 'model': 'vendor/proxy',
                                  'cli': 'oh-my-pi'})
        _, report, agent, _ = self.started(card)
        provider = self.files_of(agent)['models.yml']['providers'][proxy['id']]
        self.assertEqual(provider['baseUrl'], 'http://127.0.0.1:8878/v1')
        self.assertEqual([m['id'] for m in provider['models']], ['vendor/proxy'])
        provenance = self.provenance(report['conversationId'], report['sessionId'])
        self.assertEqual(provenance['model'], 'vendor/proxy')
        self.assertEqual(provenance['modelProvider'], 'Tool proxy')

    def test_admission_grants_nothing_and_a_grant_belongs_to_one_conversation(self):
        first, second = self.card('One'), self.card('Two')
        _, report, _, _ = self.started(first)
        chat = report['conversationId']
        self.assertIsNone(self.agents.conversations.grant(SCOPE, chat))
        status, granted = self.grant(chat)
        self.assertEqual(status, 200)
        self.assertEqual(granted['grant']['workspaceId'], 'project')
        self.assertEqual(self.agents.conversations.grant(SCOPE, chat)['workspaceId'], 'project')
        # A sibling conversation never inherits the grant.
        _, other, _, _ = self.started(second)
        self.assertIsNone(self.agents.conversations.grant(SCOPE, other['conversationId']))

    def test_a_later_granted_turn_reuses_the_conversation_with_an_execution_scope(self):
        card = self.card()
        _, first, agent, _ = self.started(card)
        chat = first['conversationId']
        self.grant(chat)
        status, second, second_agent, session = self.started(card, workspaceId='project', conversationId=chat)
        self.assertEqual(status, 201)
        self.assertEqual(second['conversationId'], chat)
        self.assertIs(second_agent, agent)
        self.assertIsNone(second_agent.workbench)
        self.assertEqual((session.workspace, session.path), ('project', str(self.path)))
        self.assertEqual(session.conversation, chat)
        # The durable binding stays scopeless: the workspace is this turn's
        # execution scope only, and the conversation was never replaced.
        self.assertEqual(self.profile_of(agent, chat)[1:3], ('', ''))
        self.assertEqual(self.profile_of(agent, chat)[4], 'conversation')

    def test_a_scopeless_card_conversation_resolves_without_a_workspace(self):
        # The restart path (AgentRuntimes.answer_decision) resolves the card from
        # its conversation snapshot the same way: scopeless, on the card's own
        # runtime. A plain card turn still requires a granted workspace.
        card = self.card()
        agent = self.agents.card_runtime(card)
        self.assertIs(self.agents._workspace_agent(agent._runtime_id, None, None, card, scopeless=True), agent)
        with self.assertRaises(InputError):
            self.agents._workspace_agent(agent._runtime_id, None, None, card)

    def test_a_conversation_card_effort_reaches_the_generated_profile(self):
        # The scopeless conversation route resolves the card from its preset and
        # must apply the card's explicit effort to the generated OMP profile
        # instead of tripping the CLI's configured-provider guard.
        card = self.cards.create({'name': 'Effort', 'endpoint': self.endpoint['id'],
                                  'model': 'vendor/exact', 'cli': 'oh-my-pi', 'effort': 'high'})
        status, report, agent, session = self.started(card)
        self.assertEqual(status, 201)
        self.assertEqual((session.provider, session.model, session.effort), ('configured', None, 'high'))
        provider = self.files_of(agent)['models.yml']['providers'][card['endpoint']]
        self.assertEqual(provider['models'][0]['thinking']['defaultLevel'], 'high')

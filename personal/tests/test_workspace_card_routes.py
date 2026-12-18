"""Synthetic workspace bindings. No CLI, home settings, account or network."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import sqlite3
from contextlib import closing
from email.message import Message
from memories import InputError, Library
from conversations import Conversations

SCOPE = 'a' * 32
OTHER = 'b' * 32

from acp_runtime import AgentRuntimes, ACPRuntime
from core_presets import CorePresets
from host import NATIVE_ROUTE, Handler
from memory_access import MemoryAccess
from native_runtime import Runtime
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
        with self.assertRaises(ValueError):
            self.api('PUT', parent['id'], model='other-model')
        child = self.api('POST', parentId=parent['id'], name='Copy')
        self.assertEqual(child['runtimeId'], 'chatgpt-plan-omp')
        self.assertEqual(child['parentId'], parent['id'])
        self.api('DELETE', parent['id'])
        self.assertEqual(self.api('GET', parent['id']), {**renamed, 'archived': True})
        self.assertEqual(self.api('GET')['presets'], [child])
        with self.assertRaises(ValueError):
            self.route(parent)
        _, config = self.route(child)
        self.assertEqual((config['provider'], config['model']), ('chatgpt-plan', 'plan-test'))

    def test_card_names_scope_to_active_cards_and_rename_is_name_only(self):
        card = self.card(name='Duplicated')
        self.api('DELETE', card['id'])
        clone = self.api('POST', name='Duplicated')
        self.assertEqual((clone['name'], clone['archived']), ('Duplicated', False))
        with self.assertRaises(ValueError):
            self.api('POST', name='duplicated')
        renamed = self.api('PUT', clone['id'], name='Renamed')
        self.assertEqual(renamed['name'], 'Renamed')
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

    def test_card_consent_isolated_and_destination_bound(self):
        first, second = self.card(), self.card('Two')
        self.handler.body = Mock(return_value={'presetId': first['id']})
        self.handler.json = Mock()
        self.handler.memory_access('check')
        key = self.handler.json.call_args.args[1]['destination']
        self.access.choose(first['id'], key, 'allow', True)
        agent = self.agents.card_runtime(first)
        agent._conversations = SimpleNamespace(library=self.handler.server.library)
        for card, allowed in ((first, True), (second, False)):
            self.assertEqual(agent._recall_access({'id': 'mind'}, 'configured', card, None)[0], allowed)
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

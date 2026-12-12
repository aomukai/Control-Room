import io
import json
from email.message import Message
from unittest import TestCase
from unittest.mock import Mock, call

from chatgpt_plan import ChatGPTPlan, MAX_RECALL_CALLS, DEFAULT_COMPACT_THRESHOLD
from simple_chat import WEB_SEARCH_TOOL, WEB_FETCH_TOOL, WEB_TOOLS


class Response(io.BytesIO):
    headers: Message


def stream(*items):
    event = {'type': 'response.completed', 'response': {
        'status': 'completed', 'output': items, 'model': 'mock-model'}}
    response = Response(b'data: ' + json.dumps(event).encode() + b'\n\n')
    response.headers = Message()
    return response


def tool(cid='one', name='web_search', arguments='{"query":"weather"}', **extra):
    return dict(type='function_call', call_id=cid, name=name, arguments=arguments, **extra)


ANSWER = {'type': 'message', 'role': 'assistant',
          'content': [{'type': 'output_text', 'text': 'done'}]}


class PlanWebTests(TestCase):
    def setUp(self):
        self.plan = ChatGPTPlan(None)
        self.request = Mock()
        self.plan._request = self.request
        self.plan._cache = ('owner', 0, [], {'mock-model': 12345})
        self.callback = Mock(return_value='plain evidence')
        self.options = dict(web_tools=[WEB_SEARCH_TOOL, WEB_FETCH_TOOL], web_call=self.callback,
                            account='owner', token='fake-token', history=[])

    def ask(self, *responses, **options):
        self.request.side_effect = responses
        return self.plan.ask('mock-model', 'hello', [], **{**self.options, **options})

    def test_web_only_replay(self):
        fetch = tool('two', 'web_fetch', '{"url":"https://example.org"}')
        text, batch, meta = self.ask(stream(tool()), stream(fetch), stream(ANSWER))
        self.assertEqual((text, meta), ('done', {'model': 'mock-model'}))
        self.assertEqual(self.callback.call_args_list, [call('web_search', {'query': 'weather'}),
                                                      call('web_fetch', {'url': 'https://example.org'})])
        for request in self.request.call_args_list:
            path, token, payload = request.args
            self.assertEqual((path, token), ('/responses', 'fake-token'))
            self.assertEqual(payload['context_management'][0]['compact_threshold'], 12345)
            self.assertFalse(payload['parallel_tool_calls'])
            self.assertNotIn('cannot execute tools', payload['instructions'])
            self.assertEqual([(t['type'], t['name']) for t in payload['tools']],
                             [('function', 'web_search'), ('function', 'web_fetch')])
        self.assertEqual(self.request.call_args.args[2]['input'], batch[:-1])
        self.assertEqual(batch[2], dict(type='function_call_output', call_id='one', output='plain evidence'))

    def test_recall_and_web(self):
        recall = Mock(responses_tools=[], permitted=Mock(return_value=True))
        recall.call.return_value = {'memory': 'example'}
        memory = tool('mem', 'recall', '{}', namespace='mind_memory')
        _, batch, _ = self.ask(stream(memory), stream(tool()), stream(ANSWER), recall=recall,
                               identity={'id': 'a'*32, 'name': 'Test'}, account='other')
        payload = self.request.call_args.args[2]
        self.assertEqual(payload['context_management'][0]['compact_threshold'], DEFAULT_COMPACT_THRESHOLD)
        self.assertEqual(payload['tools'][0]['name'], 'mind_memory')
        self.assertEqual(json.loads(batch[2]['output']), recall.call.return_value)
        recall.call.assert_called_once_with('recall', {})
        self.assertEqual(recall.permitted.call_count, 3)
        self.callback.assert_called_once()

    def test_card_web_tools(self):
        self.ask(stream(tool('check', 'check_search', '{}')), stream(ANSWER), web_tools=WEB_TOOLS)
        self.callback.assert_called_once_with('check_search', {})

    def test_denied(self):
        for item in [tool(name='other'), tool(name='web_fetch'), tool(namespace='mind_memory'),
                     tool(cid=''), tool(name='recall'), *(tool(arguments=a) for a in
                     ['[]', '{', '{"query":3}', '{"query":"x","query":"y"}', 'x'*8001])]:
            with self.subTest(item=item), self.assertRaises(RuntimeError):
                self.ask(stream(item), web_tools=[WEB_SEARCH_TOOL])
        with self.assertRaises(RuntimeError):
            self.ask(stream(tool()), web_tools=None)
        self.callback.assert_not_called()

    def test_bad_config(self):
        for options in [dict(web_call=None), dict(web_tools=[{'type': 'web_search'}])]:
            with self.assertRaises(ValueError):
                self.ask(**options)
        self.request.assert_not_called()

    def test_duplicate_and_limit(self):
        with self.assertRaisesRegex(RuntimeError, 'ID'):
            self.ask(stream(tool()), stream(tool()))
        self.callback.assert_called_once()
        self.callback.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'limit'):
            self.ask(*(stream(tool(str(i))) for i in range(MAX_RECALL_CALLS + 1)))
        self.assertEqual(self.callback.call_count, MAX_RECALL_CALLS)

    def test_result_guard(self):
        self.callback.side_effect = [None, ValueError('private'), 'fake-token']
        for _ in range(3):
            with self.assertRaises(RuntimeError) as error:
                self.ask(stream(tool()))
            self.assertNotIn('private', str(error.exception))
        self.assertEqual(self.request.call_count, 3)

"""Run with PYTHONPATH=personal python -m unittest discover -s tests."""

from collections import deque
from pathlib import Path
from threading import RLock
import unittest
from unittest.mock import Mock, patch

from acp_runtime import ACPRuntime, OmpWorkbenchRuntime, SESSION_STEERING_METHOD
from hooks import HookBus, time_budget_hook
from native_runtime import _Session
from rollover import MARKER, MAX_CHECKPOINT_BYTES, checkpoint


BODY = 'Objective: implement\nVerified: tests\nNext: inspect'


class CheckpointTest(unittest.TestCase):
    def test_last_only(self):
        prefix = f'progress\n{MARKER}\n{BODY}\n'
        self.assertEqual(checkpoint(prefix + MARKER + '\r\n' + BODY + ' again\n'), BODY + ' again')
        self.assertIsNone(checkpoint(prefix + MARKER + '\nObjective: truncated'))

    def test_invalid(self):
        for text in (None, BODY, f'quoted {MARKER}\n{BODY}', f'{MARKER} inline\n{BODY}',
                     f'{MARKER}\nObjective: work\nVerified: \nNext: test',
                     f'{MARKER}\n{BODY}'.replace('Verified:', 'verified:'),
                     f'{MARKER}\n{BODY}' + '界' * (MAX_CHECKPOINT_BYTES // 2)):
            self.assertIsNone(checkpoint(text))


class AdaptiveTest(unittest.TestCase):
    def turn(self, counts, *, enabled=True, steering=True, omp=True, workbench=False, ack=None):
        cls = OmpWorkbenchRuntime if workbench else ACPRuntime
        runtime = cls.__new__(cls)
        runtime._lock = RLock()
        runtime._data_root = Path('/nonexistent/control-room-rollover-test')
        runtime._runtime_id = 'card'
        runtime._runtime_name = 'Oh My Pi'
        runtime._plan = None
        runtime.hooks = HookBus()
        runtime.hooks.on('turn.time', 'time-budget', time_budget_hook)
        runtime.config = {'id': 'card', 'family': 'oh-my-pi' if omp else 'other', 'args': ['acp']}
        session = _Session('turn', 'mind', 'workspace', '/project', 'chat', 'sid')
        session.rollover_enabled = enabled
        session.rollover_offered = False
        if workbench:
            session.workspace = session.path = None
        server = Mock()
        server.call.side_effect = [{'protocolVersion': 1, 'agentCapabilities': {'loadSession': True},
                                    '_meta': {'steering': {'supported': steering}}}, {}]
        runtime._launch = Mock(return_value=server)
        runtime._cancel_before_turn = Mock(return_value=False)
        runtime._conversations = Mock()
        for name in ('_start_recall', '_checkpoint_capture', '_finish_capture', '_close_recall'):
            setattr(runtime, name, Mock())

        def update(kind, sid='sid', **fields):
            return {'method': 'session/update', 'params': {'sessionId': sid,
                    'update': {'sessionUpdate': kind, **fields}}}

        queue = deque([update('usage_update', 'another', used=90, size=100),
                       update('agent_message_chunk', content={'type': 'text', 'text': MARKER + '\n' + BODY}),
                       update('usage_update', inputTokens=90, size=100)])
        queue.extend(update('usage_update', used=n, size=100) for n in counts)
        queue.append({'id': 1, 'result': {'stopReason': 'end_turn'}})
        prompts = []

        def request(method, params):
            if method == 'session/prompt':
                return 1
            self.assertEqual(method, SESSION_STEERING_METHOD)
            prompts.append(params['prompt'][0]['text'])
            rpc = len(prompts) + 1
            queue.appendleft({'id': rpc, **(ack or {'result': {'outcome': 'injected'}})})
            return rpc

        server.request.side_effect = request
        server.receive.side_effect = queue.popleft
        with patch('acp_runtime.prepare_tunnel'), patch('acp_runtime._zvec_grep_mcp', return_value=None):
            runtime._run(session, 'omp', 'task', [])
        self.assertEqual(session.status, 'completed')
        server.send.assert_not_called()
        runtime._conversations.record_steer.assert_not_called()
        self.assertFalse(any(e['type'] == 'steer' for e in session.events))
        offers = [e for e in session.events if e['type'] == 'rollover']
        self.assertEqual(session.rollover_offered, bool(offers))
        return prompts, [(e['stage'], e['used'], e['size']) for e in offers]

    def test_decisions(self):
        prompts, events = self.turn([24, 25, 25, 49, 50, 34, 75, 99])
        self.assertEqual(events, [('offered', n, 100) for n in (25, 50, 75)])
        self.assertIn('continue to 50%', prompts[0])
        self.assertIn('continue to 75%', prompts[1])
        self.assertIn('No more ordinary actions', prompts[2])
        for prompt in prompts:
            self.assertIn("ripcord", prompt)
            self.assertIsNone(checkpoint(prompt))
        self.assertEqual(len(self.turn([80, 25, 51])[0]), 1)

    def test_ineligible(self):
        for options in ({'enabled': False}, {'steering': False}, {'workbench': True}, {'omp': False}):
            self.assertEqual(self.turn([90], **options), ([], []))
        self.assertEqual(self.turn([None, True, '90', -1, 24]), ([], []))

    def test_no_ack_no_eligibility(self):
        for ack in ({'error': {}}, {'result': {'outcome': 'promptRequired'}}, {'result': {}}):
            prompts, events = self.turn([75, 75], ack=ack)
            self.assertEqual(len(prompts), 1)
            self.assertEqual(events, [])

"""Run with PYTHONPATH=personal python -m unittest discover -s tests."""

from collections import deque
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import RLock
import unittest
from unittest.mock import Mock, patch

from acp_runtime import ACPRuntime, AgentRuntimes, OmpWorkbenchRuntime, SESSION_STEERING_METHOD
from hooks import HookBus, time_budget_hook
from native_runtime import CONTINUATION_QUESTION, MAX_CONTINUATION_DEPTH, _Session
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
    def turn(self, counts, *, enabled=True, steering=True, omp=True, workbench=False, ack=None, ignore_cancel=False):
        cls = OmpWorkbenchRuntime if workbench else ACPRuntime
        runtime = cls.__new__(cls)
        runtime._lock = RLock()
        runtime._closing = False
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
        if ignore_cancel:
            queue.pop()  # No prompt response or cancellation acknowledgement.
        server.receive.side_effect = lambda: queue.popleft() if queue else None
        with patch('acp_runtime.prepare_tunnel'), patch('acp_runtime._zvec_grep_mcp', return_value=None):
            runtime._run(session, 'omp', 'task', [])
        self.assertEqual(session.status, 'completed')
        if session.forced_rollover:
            server.close.assert_called_once()
            runtime._finish_capture.assert_called_once_with(session, "completed")
            server.send.assert_called_once_with({"method": "session/cancel", "params": {"sessionId": "sid"}})
            self.assertEqual(checkpoint(MARKER + "\n" + session.ripcord_payload), session.ripcord_payload)
        else:
            server.send.assert_not_called()
        runtime._conversations.record_steer.assert_not_called()
        self.assertFalse(any(e['type'] == 'steer' for e in session.events))
        offers = [e for e in session.events if e['type'] == 'rollover']
        self.assertEqual(session.rollover_offered, any(e["stage"] == "offered" for e in offers))
        return prompts, [(e['stage'], e['used'], e['size']) for e in offers]

    def test_decisions(self):
        prompts, events = self.turn([24, 25, 25, 49, 50, 34, 75, 99])
        self.assertEqual(events, [('offered', n, 100) for n in (25, 50)] + [("accepted", 75, 100)])
        self.assertIn('continue to 50%', prompts[0])
        self.assertIn('continue to 75%', prompts[1])
        self.assertEqual(len(prompts), 2)
        for prompt in prompts:
            self.assertIn("ripcord", prompt)
            self.assertIsNone(checkpoint(prompt))
        self.assertEqual(len(self.turn([80, 25, 51])[0]), 0)

    def test_ineligible(self):
        for options in ({'enabled': False}, {'workbench': True}):
            self.assertEqual(self.turn([90], **options), ([], []))
        self.assertEqual(self.turn([None, True, '90', -1, 24]), ([], []))

    def test_other_steering_agent_gets_tiers(self):
        for steering in (True, False):
            self.assertEqual(self.turn([90], omp=False, steering=steering),
                             ([], [('accepted', 90, 100)]))

    def test_unresponsive_agent_is_closed_after_interrupt_deadline(self):
        with patch("acp_runtime.CANCEL_TIMEOUT", 0):
            self.assertEqual(self.turn([76], steering=False, ignore_cancel=True),
                             ([], [('accepted', 76, 100)]))

    def test_codex_forces_once_during_tool_and_respects_cancel(self):
        runtime = ACPRuntime.__new__(ACPRuntime)
        runtime._lock = RLock()
        runtime._closing = False
        s = _Session('turn', 'mind', 'workspace', '/project', 'chat', 'sid')
        s.rollover_enabled = s.started_turn = True
        s.turn_id = 'tid'
        s.status = 'running'
        s.capture_tools['job'] = ('commandExecution', 'running')
        s.rollover_objective = 'Test objective'
        server = Mock()
        for tid in ('other', 'tid', 'tid'):
            runtime._dispatch(s, server, {'method': 'thread/tokenUsage/updated', 'params': {
                'threadId': 'sid', 'turnId': tid,
                'tokenUsage': {'last': {'totalTokens': 75}, 'modelContextWindow': 100}}})
            self.assertEqual(s.forced_rollover, tid == 'tid')
        self.assertIn('Test objective', s.ripcord_payload)
        self.assertIn('Tools in flight: 1', s.ripcord_payload)
        self.assertEqual(sum(e['type'] == 'rollover' for e in s.events), 1)
        self.assertEqual(runtime._rollover_status(s, 'cancelled'), 'completed')
        s.status = 'cancelling'
        self.assertEqual(runtime._rollover_status(s, 'completed'), 'cancelled')

    def test_no_ack_no_eligibility(self):
        for ack in ({'error': {}}, {'result': {}}, {'result': {'outcome': 'failed'}}):
            prompts, events = self.turn([50, 50], ack=ack)
            self.assertEqual(len(prompts), 1)
            self.assertEqual(events, [])


class UnansweredPromptTest(unittest.TestCase):
    """The runtime finished its turn but never answered ``session/prompt``.

    Oh My Pi's ``_session/steering`` answers ``promptRequired`` when no turn is
    live, so that reply is the only evidence the turn ended. Waiting on the
    missing prompt response left the turn "running" for as long as the operator
    left it (the turn deadline only warns), with ripcord and steering silently
    discarded."""

    def run_turn(self, *, ripcord=False, steer=None):
        runtime = ACPRuntime.__new__(ACPRuntime)
        runtime._lock = RLock()
        runtime._data_root = Path('/nonexistent/control-room-stale-turn-test')
        runtime._runtime_id = 'card'
        runtime._runtime_name = 'Oh My Pi'
        runtime._plan = None
        runtime.hooks = HookBus()
        runtime.config = {'id': 'card', 'family': 'oh-my-pi', 'args': ['acp']}
        session = _Session('turn', 'mind', 'workspace', '/project', 'chat', 'sid')
        session.rollover_enabled = True
        if ripcord:
            session.ripcord_requested = True
        if steer is not None:
            session.steers.append(steer)
        server = Mock()
        server.call.side_effect = [{'protocolVersion': 1, 'agentCapabilities': {'loadSession': True},
                                    '_meta': {'steering': {'supported': True}}}, {}]
        runtime._launch = Mock(return_value=server)
        runtime._cancel_before_turn = Mock(return_value=False)
        runtime._conversations = Mock()
        for name in ('_start_recall', '_checkpoint_capture', '_finish_capture', '_close_recall'):
            setattr(runtime, name, Mock())
        queue = deque()
        sent = []

        def request(method, params):
            sent.append(method)
            rpc = len(sent)
            if method != 'session/prompt':
                queue.append({'id': rpc, 'result': {'outcome': 'promptRequired'}})
            return rpc

        server.request.side_effect = request
        idle = []

        def receive():
            if queue:
                return queue.popleft()
            idle.append(1)
            if len(idle) > 20:
                raise RuntimeError('waiting on a prompt response that never comes')
            return None

        server.receive.side_effect = receive
        with patch('acp_runtime.prepare_tunnel'), patch('acp_runtime._zvec_grep_mcp', return_value=None):
            runtime._run(session, 'omp', 'task', [])
        kinds = [call.args[3] for call in runtime._conversations.record_lifecycle.call_args_list]
        return session, kinds, sent

    def test_ripcord_after_the_turn_finished_ends_it(self):
        session, kinds, sent = self.run_turn(ripcord=True)
        self.assertEqual(sent, ['session/prompt', SESSION_STEERING_METHOD])
        self.assertEqual(session.status, 'completed')
        self.assertFalse(session.ripcord_requested)
        failed = [e for e in session.events if e['type'] == 'rollover' and e['stage'] == 'failed']
        self.assertEqual(len(failed), 1)
        self.assertIn('already finished', failed[0]['message'])
        self.assertEqual(kinds, ['turn.reconciled'])
        self.assertEqual(session.events[-1]['type'], 'status')

    def test_undelivered_steer_ends_the_turn_and_says_so(self):
        session, kinds, _ = self.run_turn(steer='please stop')
        self.assertEqual(session.status, 'completed')
        self.assertEqual([e['status'] for e in session.events if e['type'] == 'steer'],
                         ['sent', 'promptRequired'])
        warning = [e for e in session.events if e['type'] == 'warning']
        self.assertEqual(len(warning), 1)
        self.assertIn('not delivered', warning[0]['message'])
        self.assertEqual(kinds, ['steer.failed', 'turn.reconciled'])


class HostContinuationTest(unittest.TestCase):
    """The host's own continuation must start, while a competing external start
    of the same host-owned checkpoint is still refused.

    Exercises the real chain ``Runtime._start_continuation`` ->
    ``AgentRuntimes.continue_turn`` -> ``AgentRuntimes.start`` -> ``Runtime.start``;
    the continuation callable is never mocked. The ACP launch and the sealed
    checkpoint read from the Mycelium store are stubbed: neither is under test.
    The refusal case replays the same start arguments without the internal
    marker, so the pair pins the marker as what authorizes the host's own start.
    """

    MIND = 'a' * 32
    CHAT = 'b' * 32
    TURN = 'c' * 32
    WORKSPACE = 'workspace1'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='control-room-continuation-')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.data = root / 'data'
        self.data.mkdir()
        self.project = root / 'project'
        self.project.mkdir()
        self.workspace_path = str(self.project.resolve())
        self.identity = {'id': self.MIND, 'name': 'Mind'}
        with closing(sqlite3.connect(self.data / 'acp-card.sqlite3')) as db, db:
            ACPRuntime._initialize_db(db)
            db.execute('INSERT INTO conversations(id, mycelium, workspace, path, thread_id) '
                       'VALUES (?, ?, ?, ?, NULL)',
                       (self.CHAT, self.MIND, self.WORKSPACE, self.workspace_path))

    def build(self, continuation):
        """A live ACP runtime with one finished, host-owned checkpoint turn."""
        runtime = ACPRuntime.__new__(ACPRuntime)
        runtime._lock = RLock()
        runtime._sessions = {}
        runtime._closing = False
        runtime._data_root = self.data.resolve()
        runtime._database = self.data / 'acp-card.sqlite3'
        runtime._runtime_id = 'card'
        runtime._runtime_name = 'Oh My Pi'
        runtime._plan = None
        runtime.hooks = HookBus()
        runtime.notifier = None
        runtime.workbench = None
        runtime.config = {'id': 'card', 'name': 'Oh My Pi', 'command': '/bin/true',
                          'binding': ['omp', ['acp'], None], 'settings': []}
        runtime._conversations = Mock()
        runtime._conversations.validate_identity.return_value = {'id': self.MIND}
        runtime._run = Mock()
        runtime._sealed_checkpoint = Mock(return_value=BODY)

        predecessor = _Session(self.TURN, self.MIND, self.WORKSPACE, self.workspace_path,
                               self.CHAT, None)
        predecessor.status = 'completed'
        predecessor.rollover_saved = True
        predecessor.continuation_owner = 'host'
        predecessor.continuation = continuation
        predecessor.resume = {
            'runtime_id': 'card', 'provider': 'configured', 'model': None, 'effort': None,
            'identity': self.identity, 'core_preset': None,
            'continuation_owner': 'host',
        }
        runtime._sessions[self.TURN] = predecessor

        registry = AgentRuntimes.__new__(AgentRuntimes)
        registry.lock = RLock()
        registry._refresh = Mock()
        registry.items = {'card': runtime}
        registry.card_items = {}
        registry.catalog = {'card': {'available': True}}
        runtime.continuation = registry.continue_turn
        return runtime, registry, predecessor

    def external_start(self, registry):
        """What host.py forwards for an HTTP client (or Mercury) replaying the checkpoint."""
        return registry.start('card', self.MIND, self.WORKSPACE, self.workspace_path,
                              self.CHAT, CONTINUATION_QUESTION, [], resume_from=self.TURN,
                              rollover=True, continuation_owner='host', provider='configured',
                              identity=self.identity)

    def test_competing_external_start_is_refused(self):
        for continuation in ('waiting', 'starting', 'started'):
            with self.subTest(continuation=continuation):
                runtime, registry, _ = self.build(continuation)
                with self.assertRaisesRegex(ValueError,
                                            'Control Room owns continuation for this checkpoint.'):
                    self.external_start(registry)
                self.assertEqual(list(runtime._sessions), [self.TURN])

    def test_host_start_of_its_own_continuation_is_authorized(self):
        runtime, _, predecessor = self.build(None)
        result = runtime.rollover_ready(self.MIND, self.TURN, self.WORKSPACE, resume=True)
        self.assertTrue(result['ready'])
        self.assertEqual(result['continuationOwner'], 'host')
        self.assertEqual(result['continuation']['state'], 'started')
        self.assertEqual(result['continuation']['owner'], 'host')
        successor_id = result['continuation']['sessionId']
        self.assertIsNotNone(successor_id)
        successor = runtime._sessions[successor_id]
        self.assertEqual(successor.conversation, self.CHAT)
        self.assertEqual(successor.continuation_owner, 'host')
        self.assertEqual(successor.rollover_depth, 1)
        self.assertTrue(successor.rollover_enabled)
        self.assertEqual(predecessor.continuation, 'started')
        self.assertEqual(predecessor.continuation_session, successor_id)
        self.assertEqual(len(runtime._sessions), 2)

    def started_successor(self, runtime, registry, predecessor_depth):
        """Start the successor of a finished checkpoint at a given chain depth."""
        predecessor = runtime._sessions[self.TURN]
        predecessor.rollover_depth = predecessor_depth
        self.external_start(registry)
        successor_id = [key for key in runtime._sessions if key != self.TURN][0]
        return runtime._sessions[successor_id]

    def test_a_turn_at_the_depth_limit_still_seals_its_checkpoint(self):
        """The depth bound stops the *automatic* successor, never the turn's own
        durability: a chain that reaches the bound still seals a checkpoint out
        of its handover, and the turn records why no successor was armed."""
        runtime, registry, _ = self.build(None)
        successor = self.started_successor(runtime, registry, MAX_CONTINUATION_DEPTH - 1)
        self.assertEqual(successor.rollover_depth, MAX_CONTINUATION_DEPTH)
        self.assertTrue(successor.rollover_enabled)
        reason = (f'Automatic continuation is at its depth limit ({MAX_CONTINUATION_DEPTH}); '
                  'this checkpoint is saved for a manual resume.')
        self.assertEqual(runtime._continuation_block(successor), reason)
        self.finish(runtime, successor)
        self.assertTrue(successor.rollover_saved)
        self.assertIsNone(successor.continuation)
        skipped = [event for event in successor.events
                   if event.get('stage') == 'continuation_skipped']
        self.assertEqual([event['message'] for event in skipped], [reason])
        recorded = [call for call in runtime._conversations.record_lifecycle.call_args_list
                    if call.args[3] == 'continuation.skipped']
        self.assertEqual([call.kwargs['detail'] for call in recorded], [{'reason': reason}])
        self.assertIsNone(runtime._conversations.finish_native.call_args.kwargs['continuation'])

    def test_below_the_depth_limit_the_successor_is_armed(self):
        """The bound is the limit itself: one step below it, the saved checkpoint
        still arms its own automatic successor."""
        runtime, registry, _ = self.build(None)
        successor = self.started_successor(runtime, registry, MAX_CONTINUATION_DEPTH - 2)
        self.assertEqual(successor.rollover_depth, MAX_CONTINUATION_DEPTH - 1)
        self.assertTrue(successor.rollover_enabled)
        successor.ripcord_payload = BODY
        self.assertIsNone(runtime._continuation_block(successor))

    def finish(self, runtime, predecessor, *, status='completed'):
        """Finish a turn whose checkpoint was saved, with the store mocked."""
        runtime.notifier = Mock()
        runtime._notify_outcome = Mock()
        runtime._capture_delegations = Mock()
        runtime._delegation_records = Mock(return_value=[])
        predecessor.ripcord_payload = BODY
        predecessor.rollover_enabled = True
        predecessor.status = status
        runtime._finish_capture(predecessor, status)

    def test_forced_checkpoint_arms_fresh_turn_without_model_reply(self):
        runtime, _, parent = self.build(None)
        parent.status = 'running'
        parent.rollover_enabled = True
        parent.rollover_saved = False
        parent.rollover_objective = 'Implement the access journal'
        parent.thread_id = 'old-thread'
        runtime._force_rollover(parent, 76, 100)
        runtime._sealed_checkpoint.return_value = parent.ripcord_payload
        runtime._capture_delegations = Mock()
        runtime._delegation_records = Mock(return_value=[])
        runtime._finish_capture(parent, runtime._rollover_status(parent, 'cancelled'))
        self.assertTrue(parent.rollover_saved)
        self.assertEqual(parent.continuation, 'waiting')
        parent.status = 'completed'
        child = runtime._sessions[runtime._start_continuation(parent)]
        self.assertIsNone(child.thread_id)
        self.assertEqual(child.conversation, parent.conversation)
        self.assertIn(parent.rollover_objective, child.editor_context)

    def test_saved_but_unarmed_checkpoint_records_why(self):
        runtime, _, predecessor = self.build(None)
        predecessor.continuation_owner = 'caller'
        self.finish(runtime, predecessor)
        self.assertTrue(predecessor.rollover_saved)
        self.assertIsNone(predecessor.continuation)
        reason = "This checkpoint's continuation is owned by its caller."
        skipped = [event for event in predecessor.events
                   if event.get('stage') == 'continuation_skipped']
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]['message'], reason)
        self.assertEqual(skipped[0]['turnId'], self.TURN)
        recorded = [call for call in runtime._conversations.record_lifecycle.call_args_list
                    if call.args[3] == 'continuation.skipped']
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0].kwargs['detail'], {'reason': reason})
        self.assertIsNone(runtime._conversations.finish_native.call_args.kwargs['continuation'])
        runtime._conversations.record_decision.assert_not_called()

    def test_a_pause_is_never_reported_as_a_skipped_continuation(self):
        runtime, _, predecessor = self.build(None)
        predecessor.ripcord_wait = True
        predecessor.ripcord_question = 'Which database?'
        self.finish(runtime, predecessor)
        self.assertFalse(any(event.get('stage') == 'continuation_skipped'
                             for event in predecessor.events))
        self.assertFalse(any(call.args[3] == 'continuation.skipped'
                             for call in runtime._conversations.record_lifecycle.call_args_list))
        self.assertEqual([event['stage'] for event in predecessor.events
                          if event['type'] == 'rollover'], ['awaiting_user'])
        runtime._conversations.record_decision.assert_called_once()

    def test_waiter_resolves_a_non_completed_turn_as_failed(self):
        runtime, _, predecessor = self.build('waiting')
        runtime.notifier = Mock()
        predecessor.status = 'cancelled'
        runtime._wait_for_continuation(predecessor)
        self.assertEqual(predecessor.continuation, 'failed')
        self.assertEqual(predecessor.continuation_error,
                         'The turn was cancelled before its continuation could start.')
        runtime._conversations.set_continuation.assert_called_once_with(
            self.MIND, self.CHAT, self.TURN, 'failed', session_id=None,
            error=predecessor.continuation_error)
        self.assertEqual([event['stage'] for event in predecessor.events
                          if event['type'] == 'rollover'], ['continuation_failed'])
        failed = [call for call in runtime._conversations.record_lifecycle.call_args_list
                  if call.args[3] == 'continuation.failed']
        self.assertEqual([call.kwargs['detail'] for call in failed],
                         [{'reason': predecessor.continuation_error}])

    def test_failed_continuation_recovers_through_one_successor(self):
        runtime, registry, predecessor = self.build('failed')
        predecessor.continuation_error = 'The turn failed before its continuation could start.'
        result = runtime.rollover_ready(self.MIND, self.TURN, self.WORKSPACE, resume=True)
        self.assertTrue(result['ready'])
        self.assertEqual(result['continuation']['state'], 'started')
        successor_id = result['continuation']['sessionId']
        self.assertIsNotNone(successor_id)
        self.assertEqual(len(runtime._sessions), 2)
        again = runtime.rollover_ready(self.MIND, self.TURN, self.WORKSPACE, resume=True)
        self.assertEqual(again['continuation']['state'], 'started')
        self.assertEqual(again['continuation']['sessionId'], successor_id)
        self.assertEqual(len(runtime._sessions), 2)
        # Once the successor is done, a competing external replay of the same
        # checkpoint is still refused by the single-starter guard.
        runtime._sessions[successor_id].status = 'completed'
        with self.assertRaisesRegex(ValueError,
                                    'Control Room owns continuation for this checkpoint.'):
            self.external_start(registry)
        self.assertEqual(list(runtime._sessions), [self.TURN, successor_id])

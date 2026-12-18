"""Host-owned continuation of a saved checkpoint, with no browser involved.

The seal itself is covered by test_ide_continuation; here the readiness gate is
supplied directly so the continuation state machine is tested on its own.
"""
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import TestCase

import native_runtime
from acp_runtime import AgentRuntimes
from native_runtime import CONTINUATION_QUESTION, Runtime, _Session


class HostOwnedContinuation(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Runtime(self.tmp.name)
        self.calls = []

    def session(self, **fields):
        turn = _Session('turn-1', 'mind', 'ws', '/work', 'chat', None)
        turn.status, turn.rollover_enabled, turn.rollover_saved = 'completed', True, True
        turn.resume = {'runtime_id': 'codex', 'provider': 'configured', 'memory_grant': None}
        turn.ripcord_payload = 'body'  # a checkpoint this turn saved
        turn.remember_message('answer', 'the reply')
        for key, value in fields.items():
            setattr(turn, key, value)
        self.runtime._sessions[turn.id] = turn
        return turn

    def readiness(self, ready):
        """Stand in for the sealed checkpoint: readiness, never elapsed time."""
        state = {'ready': ready}
        self.runtime._sealed_checkpoint = lambda session, workspace, read=False: (
            ('body' if read else True) if state['ready'] and session.rollover_saved else None)
        return state

    def arm(self, turn):
        """The arming _finish_capture decides for this turn, then its waiter."""
        self.runtime.continuation = lambda session, memory_grant=None: (
            self.calls.append((session.id, memory_grant)), {'sessionId': 'next-turn'})[1]
        if self.runtime._can_arm_continuation(turn):
            turn.continuation = 'waiting'
            self.runtime._schedule_continuation(turn)

    def settle(self, turn, seconds=10):
        end = monotonic() + seconds
        while turn.continuation == 'waiting' and monotonic() < end:
            sleep(.05)
        return turn.continuation

    def test_starts_once_without_a_browser_and_stays_idempotent(self):
        turn = self.session()
        self.readiness(True)
        self.arm(turn)
        self.assertEqual(self.settle(turn), 'started')
        self.assertEqual(self.calls, [(turn.id, None)])
        self.assertEqual(turn.continuation_session, 'next-turn')
        # A browser report after the fact never starts a second turn.
        report = self.runtime.rollover_ready('mind', turn.id, 'ws', resume=True)
        self.assertEqual(report['continuation'], {'state': 'started', 'owner': 'host',
                                                  'sessionId': 'next-turn', 'message': None})
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.runtime.rollover_ready('mind', turn.id, 'ws'), report)

    def test_waits_for_readiness_then_fails_over_to_one_retry(self):
        turn = self.session()
        state = self.readiness(False)
        native_runtime.CONTINUATION_WAIT_SECONDS = 1
        self.addCleanup(setattr, native_runtime, 'CONTINUATION_WAIT_SECONDS', 540)
        self.arm(turn)
        self.assertEqual(self.settle(turn), 'failed')
        self.assertEqual(self.calls, [])
        self.assertIn('not ready in time', turn.continuation_error)
        report = self.runtime.rollover_ready('mind', turn.id, 'ws')
        self.assertFalse(report['ready'])
        self.assertEqual(report['continuation']['message'], turn.continuation_error)
        # Readiness arrives: the retry starts once and is idempotent.
        state['ready'] = True
        self.assertEqual(self.runtime.rollover_ready('mind', turn.id, 'ws', resume=True)['continuation']['state'],
                         'started')
        self.runtime.rollover_ready('mind', turn.id, 'ws', resume=True)
        self.assertEqual(self.calls, [(turn.id, None)])

    def test_explicit_stop_halts_a_pending_continuation(self):
        turn = self.session()
        self.readiness(False)
        self.arm(turn)
        self.assertEqual(self.runtime.cancel('mind', turn.id),
                         {'status': 'completed', 'stopped': [], 'continuation': None})
        self.assertEqual(self.settle(turn), 'failed')
        self.assertEqual(turn.continuation_error, 'Continuation cancelled.')
        self.assertEqual(self.calls, [])
        report = self.runtime.rollover_ready('mind', turn.id, 'ws')
        self.assertEqual(report['continuation']['message'], 'Continuation cancelled.')

    def test_adaptive_off_and_a_pending_question_never_arm(self):
        off = self.session(rollover_enabled=False, rollover_saved=False)
        self.readiness(True)
        self.arm(off)
        self.assertIsNone(off.continuation)
        self.assertEqual(self.calls, [])
        report = self.runtime.rollover_ready('mind', off.id, 'ws', resume=True)
        self.assertEqual(report, {'ready': False, 'continuationOwner': 'host', 'continuation': None})
        self.assertEqual(self.calls, [])
        # A saved checkpoint on a turn whose adaptive rollover was off is never
        # continued automatically; only the user's explicit resume asks for it.
        legacy = self.session(rollover_enabled=False)
        legacy.id = 'turn-2'
        self.runtime._sessions[legacy.id] = legacy
        self.arm(legacy)
        self.assertIsNone(legacy.continuation)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.runtime.rollover_ready('mind', legacy.id, 'ws', resume=True)['continuation']['state'],
                         'started')
        self.assertEqual(self.calls, [(legacy.id, None)])
        self.calls.clear()
        paused = self.session(ripcord_wait=True)
        paused.id = 'turn-3'
        self.runtime._sessions[paused.id] = paused
        self.arm(paused)
        self.assertIsNone(paused.continuation)
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(ValueError, 'waiting'):
            self.runtime.rollover_ready('mind', paused.id, 'ws', resume=True)


class HeadlessDispatch(TestCase):
    """A Lantern Line dispatch continues through the same start entry point."""

    def test_continuation_replays_the_saved_binding_through_start(self):
        class Recorder:
            continue_turn = AgentRuntimes.continue_turn

            def start(self, *args, **kwargs):
                self.called = (args, kwargs)
                return {'sessionId': 'next-turn'}

        turn = _Session('turn-1', 'mind', 'ws', '/work', 'chat', None)
        turn.resume = {'runtime_id': 'codex', 'provider': 'configured', 'memory_grant': 'grant',
                       'continuation_owner': 'caller'}
        recorder = Recorder()
        self.assertEqual(recorder.continue_turn(turn), {'sessionId': 'next-turn'})
        args, kwargs = recorder.called
        self.assertEqual(args[:6], ('codex', 'mind', 'ws', '/work', 'chat', CONTINUATION_QUESTION))
        self.assertEqual(args[6], [])
        # The predecessor's ownership is replayed, so the new turn keeps it, and
        # the host marks this as its own start of the continuation it owns.
        self.assertEqual(kwargs, {'resume_from': 'turn-1', 'rollover': True, 'provider': 'configured',
                                  'memory_grant': 'grant', 'continuation_owner': 'caller',
                                  'own_continuation': True})
        recorder.continue_turn(turn, memory_grant='fresh')
        self.assertEqual(recorder.called[1]['memory_grant'], 'fresh')

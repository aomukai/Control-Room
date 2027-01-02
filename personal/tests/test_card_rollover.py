import unittest
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, call, patch

from native_runtime import Runtime, _Session
from simple_chat import SimpleChat, InputError

BODY = "Objective: finish\nVerified: started\nNext: check"


class CardRollover(unittest.TestCase):
    def test_capture_only_remembered_handoffs(self):
        with TemporaryDirectory() as root:
            runtime = Runtime(root)
            runtime._conversations = MagicMock()
            for remember, body, expected in [(True, BODY, True), (False, BODY, False), (True, None, False)]:
                turn = _Session('one', 'scope', '', '', 'chat', None)
                turn.card_chat = turn.rollover_enabled = True
                turn.card_remember = remember
                turn.remember_message('item', 'working')
                turn.ripcord_payload = body
                runtime._finish_capture(turn, 'completed')
                self.assertEqual(runtime._conversations.finish_native.call_args.kwargs['capture'], expected)

    def setUp(self):
        self.chat = MagicMock()
        self.db = MagicMock()
        self.db.execute.return_value.fetchone.return_value = ('old',)
        self.history = self.chat.conversations.db.return_value.__enter__.return_value
        self.chat.codex.start.return_value = dict(sessionId='one', turnId='one', conversationId='chat')
        self.activity = MagicMock()

    def reply(self):
        return SimpleChat._codex_reply(self.chat, self.db, 'scope', 'storage', {'id':'card'},
                                      'question', [], self.activity, remember=True)

    def test_each_chat_ignores_legacy_mapping_and_uses_only_current_receipts(self):
        self.chat.codex.events.return_value = dict(status='completed', cursor=1)
        self.history.execute.return_value.fetchone.return_value = ('done',)
        for index in range(2):
            ids = [str(index)]
            SimpleChat._codex_reply(self.chat, self.db, 'scope', 'storage', {'id':'card'},
                                    str(index), ids, remember=True)
            args, kwargs = self.chat.codex.start.call_args
            self.assertEqual(args[3:], (None, str(index), []))
            self.assertEqual(kwargs['recall_ids'], ids)
        self.db.execute.assert_not_called()

    def test_incomplete_checkpoint_is_private(self):
        self.chat.codex.events.return_value = dict(status='completed', cursor=1)
        self.history.execute.return_value.fetchone.return_value = ('[MYCELIUM_CHECKPOINT]\npartial',)
        with self.assertRaises(InputError):
            self.reply()

    @patch('simple_chat.time.sleep')
    def test_failed_context_then_follow_new_chain(self, sleep):
        self.history.execute.return_value.fetchone.side_effect = [('final',)]
        self.chat.codex.events.side_effect = [
            dict(status='completed', cursor=4, continuation=dict(state='waiting')),
            dict(status='completed', cursor=5, continuation=dict(state='started', sessionId='two')),
            dict(status='completed', cursor=1)]
        self.assertEqual(self.reply(), ('final', 'chat'))
        self.assertIsNone(self.chat.codex.start.call_args.args[3])
        self.assertTrue(self.chat.codex.start.call_args.kwargs['_card_remember'])
        self.assertEqual(self.chat.codex.events.call_args, call('scope', 'two', 0))
        self.assertEqual(self.activity.native_session, 'two')
        self.assertEqual(self.history.execute.call_args.args[1], ('chat', 'two'))

    def test_held_checkpoint_only_shows_question(self):
        self.history.execute.return_value.fetchone.side_effect = [('working\n[MYCELIUM_CHECKPOINT]\n'+BODY,)]
        self.chat.codex.events.return_value = dict(status='completed', cursor=1)
        self.chat.conversations.decision.return_value = dict(state='pending', question='Which file?')
        self.assertEqual(self.reply(), ('Which file?', 'chat'))

    def test_failed_handoff_is_not_an_answer(self):
        self.chat.codex.events.return_value = dict(status='completed', cursor=1, continuation=dict(state='failed'))
        with self.assertRaises(InputError):
            self.reply()


class CardHandoffIntegration(unittest.TestCase):
    def test_forced_handoff_with_real_memory(self):
        from pathlib import Path
        from tests.test_native_workbench import SOURCE
        from memories import Library
        from conversations import Conversations
        from native_runtime import Runtime
        from acp_runtime import AgentRuntimes
        if not (SOURCE / 'mycelium/store.py').is_file():
            self.skipTest('requires Mycelium')
        with TemporaryDirectory() as root:
            library = Library(Path(root), SOURCE)
            scope = library.start_personal_ai('TestMind')['id']
            history = Conversations(library, Path(root))
            runtime = Runtime(root, conversations=history)
            runtime.memory_destination = lambda provider: None
            runtime._command = MagicMock(return_value=['codex'])
            agents = AgentRuntimes(root, history, runtime)
            seen = []

            def simulate_model(turn, *args):
                seen.append(turn)
                turn.set_status('running')
                turn.started_turn = True
                if len(seen) == 1:
                    runtime._force_rollover(turn, 80000, 100000)
                else:
                    turn.remember_message('item', 'final', complete=True)
                runtime._finish_capture(turn, 'completed')
                turn.set_status('completed')
                runtime._schedule_continuation(turn)

            runtime._run = simulate_model
            chat = MagicMock(library=library, conversations=history, codex=runtime)
            db = MagicMock()
            db.execute.return_value.fetchone.return_value = None
            try:
                card = dict(id='b'*32, name='Test', runtimeId='codex', provider='configured', cli='codex')
                answer, uid = SimpleChat._codex_reply(chat, db, scope, 'storage', card, 'question', [], remember=True)
                self.assertEqual(answer, 'final')
                self.assertEqual(len(seen), 2)
                self.assertTrue(seen[1].card_chat and seen[1].card_remember)
                self.assertEqual(uid, seen[0].conversation)
                self.assertIn('Host context limit', seen[1].editor_context)
            finally:
                agents.close()
                history.close()

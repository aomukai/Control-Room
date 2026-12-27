import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock
from time import monotonic, sleep
from tests.test_native_workbench import SOURCE
from tests.support import symlinks_available
from conversations import Conversations
from memories import Library
from native_runtime import Runtime


@skipUnless((SOURCE/'mycelium/store.py').is_file(), 'requires Mycelium')
class IdeContinuation(TestCase):
    @skipUnless(os.name == "posix", "OMP usage sampling uses POSIX dir_fd and O_NOFOLLOW")
    @skipUnless(symlinks_available(), "creating symlinks is not permitted")
    def test_live_usage(self):
        from acp_runtime import _OmpUsage
        with TemporaryDirectory() as tmp:
            sid = 'b'*36
            sample = _OmpUsage(tmp, 'agent', 'chat', sid)
            folder = Path(tmp).joinpath(*sample.parts)
            folder.mkdir(parents=True)
            row = b'{"type":"message","message":{"role":"assistant","usage":{"totalTokens":32770}}}'
            file = folder / ('date_' + sid + '.jsonl')
            file.write_bytes(row)
            self.assertIsNone(sample.sample())
            file.write_bytes(row+b'\n')
            self.assertEqual(sample.sample(), 32770)
            self.assertIsNone(sample.sample())
            other = folder / 'different.jsonl'
            file.rename(other)
            file.symlink_to(other)
            self.assertIsNone(sample.sample())

    def test_wait_for_reply(self):
        self.test_sealed_handoff(wait=True)

    def test_sealed_handoff(self, wait=False):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as work:
            lib = Library(Path(tmp), SOURCE)
            scope = lib.start_personal_ai('TestMind')['id']
            conv = Conversations(lib, Path(tmp))
            try:
                runtime = Runtime(tmp, conversations=conv)
                runtime.memory_destination = lambda provider: None
                runtime._run = Mock()
                def start(text, chat=None, resume=None):
                    result = runtime.start(scope, 'ws', work, chat, text, [], identity=lib.identity(scope),
                                           rollover=True, resume_from=resume)
                    turn = runtime._sessions[result['turnId']]
                    turn.worker.join()
                    return turn
                first = start('original private transcript')
                self.assertTrue(first.rollover_enabled)
                self.assertEqual(first.context_status()['status'], 'unknown')
                first.started_turn = True
                first.thread_id, first.turn_id = 'thread', 'turn'
                with runtime._conversation_db() as db:
                    db.execute('UPDATE conversations SET thread_id=? WHERE id=?', ('thread',first.conversation))
                first.set_status('running')
                server = Mock()
                server.request.return_value = 9
                usage = {'method':'thread/tokenUsage/updated', 'params':{'turnId':'turn','threadId':'thread',
                         'tokenUsage':{'modelContextWindow':131072,'last':{'totalTokens':32768},'total':{'totalTokens':400000}}}}
                for _ in range(2):
                    runtime._dispatch(first, server, usage)
                server.request.assert_called_once()
                self.assertFalse(first.rollover_offered)
                runtime._dispatch(first, server, {'id':9,'result':{'turnId':'turn'}})
                self.assertTrue(first.rollover_offered)
                first.remember_message('item', 'not repeated '*400+'\n[MYCELIUM_CHECKPOINT]\nObjective: test\nVerified: checked\nNext: run fixture',complete=True)
                self.assertFalse(first.rollover_saved)
                runtime.request_ripcord(scope, first.id)
                payload = dict(objective='test', verified='checked '+('実'*3700), next_action='run fixture')
                import subprocess, os, sys
                runtime._start_recall(first)
                try:
                    import json
                    def check():
                        return json.loads(subprocess.check_output([sys.executable, 'ripcord.py', '--context-status'],
                            env={**os.environ, 'CONTROL_ROOM_RECALL_URL': first.recall_url},
                            cwd=Path(__file__).resolve().parents[1]))
                    self.assertEqual(check()['used'], 32768)
                    first.emit('usage', context_used=94000, context_size=131072)
                    first.emit('usage', input=99, output=33)
                    self.assertEqual(check()['before_safety'], 98304-94000)
                    self.assertIsNone(first.ripcord_payload)
                    result = subprocess.run([sys.executable, 'ripcord.py', '--objective', 'test',
                                             '--verified', payload['verified'], '--next-action', 'run fixture',
                                             *(['--ask-user', 'Which option?'] if wait else [])],
                                            env={**os.environ, 'CONTROL_ROOM_RECALL_URL': first.recall_url},
                                            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('accepted',result.stdout)
                finally:
                    runtime._close_recall(first)
                with self.assertRaises(ValueError):
                    runtime._accept_ripcord(first, payload)
                runtime._dispatch(first, server, {'method':'turn/completed', 'params':{
                    'threadId':'thread','turn':{'id':'turn','status':'interrupted'}}})
                self.assertEqual(first.final_status,'completed')
                runtime._finish_capture(first,first.final_status)
                first.set_status('completed')
                with self.assertRaises(ValueError):
                    runtime.rollover_ready(scope, first.id, 'wrong')
                end = monotonic()+12
                if wait:
                    self.assertTrue(any(ev.get('stage')=='awaiting_user' for ev in first.events))
                    self.assertFalse(any(ev.get('stage')=='checkpoint' for ev in first.events))
                    with self.assertRaisesRegex(ValueError,'waiting'):
                        start('Resume from your verified checkpoint.', first.conversation, first.id)
                    with self.assertRaisesRegex(ValueError,'waiting'):
                        runtime.rollover_ready(scope,first.id,'ws')
                    while not runtime._sealed_checkpoint(first,'ws',read=False):
                        self.assertLess(monotonic(),end)
                        sleep(.05)
                    second = start('Option B', first.conversation)
                    self.assertIsNone(second.thread_id)
                    self.assertIn('Which option?',second.editor_context)
                    self.assertIn('Next: run fixture',second.editor_context)
                    return
                while not runtime.rollover_ready(scope,first.id,'ws')['ready']:
                    self.assertLess(monotonic(),end)
                    sleep(.05)
                second = start('Resume from your verified checkpoint.', first.conversation, first.id)
                self.assertEqual(first.conversation,second.conversation)
                self.assertIsNone(second.thread_id)
                self.assertIn('Next: run fixture',second.editor_context)
                self.assertNotIn('not repeated',second.editor_context)
                self.assertNotIn('private transcript',second.editor_context)
                with self.assertRaises(ValueError):
                    runtime.rollover_ready(scope,first.id,'ws')
            finally:
                conv.close()

    def test_independent_subagent_rollovers(self):
        self._successive_host_rollovers(child=True)

    def test_successive_host_rollovers(self):
        self._successive_host_rollovers(child=False)

    def _successive_host_rollovers(self, *, child):
        import json
        import subprocess
        import sys
        from contextlib import ExitStack
        from acp_runtime import AgentRuntimes
        with TemporaryDirectory() as tmp, TemporaryDirectory() as work, ExitStack() as cleanup:
            lib = Library(Path(tmp), SOURCE)
            scope = lib.start_personal_ai('TestMind')['id']
            conv = Conversations(lib, Path(tmp))
            cleanup.callback(conv.close)
            runtime = Runtime(tmp, conversations=conv)
            runtime.memory_destination = lambda provider: None
            runtime._run = Mock()
            runtime._command = Mock(return_value=['codex'])
            config = Path(tmp) / "agents.json"
            config.write_text(json.dumps([dict(id="fixture", name="Fixture ACP",
                                               command=sys.executable, args=[])]))
            agents = AgentRuntimes(tmp, conv, runtime, config_file=config)
            cleanup.callback(agents.close)
            reports = []

            def observe_start(previous):
                # Read during the gap between insertion and publication of the new ID.
                result = agents.continue_turn(previous)
                reports.append(runtime.rollover_ready(scope, previous.id, workspace))
                return result

            runtime.continuation = observe_start
            parent_runtime = agents.items["fixture"] if child else runtime
            parent_runtime._run = Mock()
            parent_runtime.memory_destination = lambda provider: None
            result = agents.start("fixture" if child else "codex", scope, 'ws', work, None, 'start', [],
                                  identity=lib.identity(scope), rollover=True)
            if child:
                parent = parent_runtime._sessions[result['sessionId']]
                parent.worker.join()
                parent.set_status("running")
                card = dict(id="a"*32, name="Child", runtimeId="codex", provider="configured")
                selection = ("codex", dict(provider="configured", core_preset=card))
                result = agents.start_subagent(scope, parent.id, "independent task",
                                                selection=selection, helper_id="scout")
                from helper_dispatch import dispatch
                retry = dict(action="delegate", id="scout", card=card["id"], objective="independent task")
                self.assertEqual(dispatch(agents, parent, retry)["conversation"], result["conversationId"])
                with self.assertRaises(ValueError):
                    dispatch(agents, parent, dict(retry, objective="different task"))
                parent.started_turn = True
                parent_runtime._finish_capture(parent, "completed")
                parent.set_status("completed")
                with self.assertRaises(ValueError):
                    agents.start_subagent(scope, parent.id, "stale request")
                urls = set()
            chat = result['conversationId']
            turn = runtime._sessions[result['sessionId']]
            workspace = "" if child else "ws"
            for index in range(4):
                turn.worker.join()
                turn.started_turn = True
                turn.set_status("running")
                if child:
                    self.assertTrue(turn.recall_enabled)
                    self.assertEqual(turn.resume["core_preset"]["id"], card["id"])
                    self.assertFalse(turn.path)
                    self.assertIsNone(turn.grant)
                    runtime._start_recall(turn)
                    try:
                        self.assertNotIn(turn.recall_url, urls)
                        urls.add(turn.recall_url)
                        response = subprocess.check_output(
                            [sys.executable, "-B", Path(__file__).resolve().parents[1] / "omp_memory.py",
                             "recall", ""], env={**os.environ, "CONTROL_ROOM_RECALL_URL": turn.recall_url})
                        self.assertIn("memories", json.loads(response))
                    finally:
                        runtime._close_recall(turn)
                if index == 3:
                    break
                turn.emit('usage', context_used=90000, context_size=100000)
                restarting = not child and index == 0
                if restarting:
                    agents.restart_host = Mock()
                    runtime._start_recall(turn)
                    try:
                        subprocess.check_call([sys.executable, "-B", "ripcord.py", "--restart",
                            "--continuation", "resume", "--objective", "test", "--verified", "checked",
                            "--next-action", "stage 1"], cwd=Path(__file__).resolve().parents[1],
                            env={**os.environ, "CONTROL_ROOM_RECALL_URL": turn.recall_url})
                    finally:
                        runtime._close_recall(turn)
                else:
                    runtime._accept_ripcord(turn, dict(objective='test', verified='checked',
                                                        next_action=f'stage {index + 1}'))
                runtime._finish_capture(turn, 'completed')
                turn.set_status('completed')
                pending = runtime.events(scope, turn.id, 0)
                self.assertTrue(pending['rolloverEnabled'])
                self.assertEqual(pending['continuation']['state'], 'waiting')
                runtime._schedule_continuation(turn)
                end = monotonic() + 15
                if restarting:
                    while not agents.restart_host.called:
                        self.assertLess(monotonic(), end)
                        sleep(.05)
                    agents.restart_host.assert_called_once_with(turn)
                    self.assertEqual([r["turnId"] for r in conv.pending_continuations(scope)], [turn.id])
                    self.assertEqual(reports, [])
                    del runtime._sessions[turn.id]
                    agents.adopt_pending()
                    agents.adopt_pending()
                    turn = runtime._sessions[turn.id]
                while turn.continuation in ('waiting', 'starting'):
                    self.assertLess(monotonic(), end)
                    sleep(.05)
                batch = runtime.events(scope, turn.id, 0)
                self.assertEqual(batch['status'], 'completed')
                successor = batch['continuation']['sessionId']
                self.assertTrue(successor, batch['continuation'])
                self.assertEqual(reports[index]['continuation']['state'], 'starting')
                self.assertEqual(batch['events'][-1]['stage'], 'continued')
                self.assertEqual(batch['events'][-1]['sessionId'], successor)
                self.assertEqual(runtime.rollover_ready(scope, turn.id, workspace)['continuation'],
                                 batch['continuation'])
                turn = runtime._sessions[successor]
                self.assertEqual(turn.conversation, chat)
                self.assertEqual("Control Room restarted, please continue." in turn.editor_context, restarting)
                self.assertIn(f'Next: stage {index + 1}', turn.editor_context)
            self.assertEqual(len(conv.read(scope, chat)['turns']), 4)
            if child:
                self.assertNotEqual(parent.conversation, chat)
                result = dispatch(agents, parent, dict(action="result", id="scout"))
                self.assertEqual(result["conversation"], chat)
                self.assertEqual(result["state"], "running")
                self.assertIsNone(result["answer"])
                report = dispatch(agents, parent, dict(action="steer", id="scout", text="follow up"))
                self.assertEqual(report["pending"], 1)
                self.assertEqual(list(turn.steers), ["follow up"])
                stopped = dispatch(agents, parent, dict(action="cancel", id="scout"))
                self.assertIn(turn.id, stopped["stopped"])
                with conv.db(scope) as db:
                    rows = db.execute("""SELECT snapshot FROM turn_provenance p
                        JOIN turns t ON t.id=p.turn WHERE t.chat=?""", (chat,)).fetchall()
                for row in rows:
                    provenance = json.loads(row[0])
                    self.assertEqual(provenance["parentTurnId"], parent.id)
                    self.assertEqual(provenance["parentConversationId"], parent.conversation)


class RestartGuard(TestCase):
    def test_only_restart_an_idle_service_with_one_recoverable_checkpoint(self):
        from unittest.mock import MagicMock, patch
        from host import restart_for_checkpoint
        server = MagicMock()
        session = Mock(id="turn", mycelium="scope")
        server.agents.active_sessions.return_value = []
        server.simple_chat._live = {}
        server.conversations.db.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
        with patch("host.storage_cutover.unit_name", return_value=None) as unit, \
                patch("host.subprocess.run") as run:
            with self.assertRaises(ValueError):
                restart_for_checkpoint(server, session)
            unit.return_value = "control-room"
            server.conversations.pending_continuations.return_value = []
            with self.assertRaises(ValueError):
                restart_for_checkpoint(server, session)
            server.conversations.pending_continuations.return_value = [{"turnId": "turn"}]
            server.agents.active_sessions.return_value = [{"turnId": "other"}]
            with self.assertRaises(ValueError):
                restart_for_checkpoint(server, session)
            run.assert_not_called()
            server.agents.active_sessions.return_value = [dict(turnId="worker", durableHelper=True)]
            query = server.conversations.db.return_value.__enter__.return_value.execute
            query.return_value.fetchone.return_value = ("unattached",)
            with self.assertRaises(ValueError):
                restart_for_checkpoint(server, session)
            query.return_value.fetchone.return_value = None
            run.return_value.returncode = 0
            restart_for_checkpoint(server, session)
            self.assertEqual(query.call_args.args[1], ('["worker"]',))
            run.reset_mock()
            server.agents.active_sessions.return_value = []
            restart_for_checkpoint(server, session)
            run.assert_called_once_with(["systemctl", "--user", "--no-block", "restart",
                                         "control-room.service"], capture_output=True, timeout=10)

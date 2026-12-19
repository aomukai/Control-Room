import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from types import SimpleNamespace
from threading import Lock
from tests.test_native_workbench import SOURCE
from memories import Library, InputError
from conversations import Conversations
from dream_work import DreamWork


@unittest.skipUnless((SOURCE/'mycelium/store.py').exists(), 'requires Mycelium')
class DreamTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.lib=Library(root,SOURCE)
        self.scope=self.lib.start_personal_ai('Bench')['id']
        self.plan=root/f'dream-plan-{self.scope}.json'
        self.ids = [self.lib.capture(self.scope,'example memory '*11+str(i))['id'] for i in range(2)]
        conv=Conversations(self.lib,root)
        self.addCleanup(conv.close)
        self.server=SimpleNamespace(library=self.lib, conversations=conv, presets=Mock(), agents=Mock(),
                  simple_chat=SimpleNamespace(_live_lock=Lock(),_live={}),openai_providers=Mock())
        self.work=DreamWork(self.server)
        self.settings=dict(semantic=False,structural=True,associative=True,cardId='a'*32)
        with conv.db(self.scope) as db:
            db.execute("insert into chats values ('c','test','now')")
            for i in range(2):
                db.execute("insert into turns(id,chat,created,question,core,state,capture,evidence) values (?,'c','now','hi','test','complete',0,?)",(str(i),json.dumps(self.ids)))

    def raw(self, text, turn='0', *, imported=False, snapshot=True):
        conv = self.server.conversations
        conv.close()  # drive capture deterministically, without the outbox worker
        with conv.db(self.scope) as db:
            db.execute('UPDATE turns SET answer=?,capture=1 WHERE id=?',(text,turn))
            if imported:
                db.execute("INSERT INTO chat_kinds VALUES ('c','chatgpt-import')")
            if snapshot:
                conv.record_provenance(db,self.scope,'c',turn,'test',None,presetId='a'*32)
            conv.queue(db,'c',turn,'hi',text)
            raw=db.execute('SELECT snapshot FROM turn_provenance WHERE turn=?',(turn,)).fetchone()
            ids=[]
            for op,body in db.execute('SELECT id,body FROM outbox WHERE turn=? ORDER BY rowid',(turn,)).fetchall():
                source=('chatgpt-import/' if imported else 'conversation/')+op
                key=self.lib.capture(self.scope,body,operation_id=op,source=source,
                                     provenance=json.loads(raw[0]) if raw else None)['id']
                ids.append(key)
                db.execute("UPDATE outbox SET state='sealed',receipt=? WHERE id=?",(key,op))
            return ids

    def report(self):
        self.work.run(self.settings,lambda:False)
        return json.loads(self.plan.read_text())

    def test_parts_and_missing_tail(self):
        ids=self.raw('星'*1500)
        report=self.report()
        self.assertEqual(report['messageParts'],[ids[1:]])
        self.assertEqual(report['messageIssues'],[])
        self.assertNotIn('星',json.dumps(report,ensure_ascii=False))
        with self.server.conversations.db(self.scope) as db:
            db.execute('DELETE FROM outbox WHERE part=2')
        report=self.report()
        self.assertFalse(report['messageParts'])
        self.assertEqual(set(report['unverified']),set(ids[1:]))
        self.assertEqual(report['messageIssues'][0]['reason'],'missing_or_extra_part')
        self.assertTrue(set(ids[1:]).isdisjoint(report['structural']))

    def test_independent_repeats_and_unknown_history(self):
        a=self.raw('hi',snapshot=False)
        b=self.raw('hi','1')
        result=self.report()
        self.assertEqual(result['exactRepeats'],[[a[0],b[0]],[a[1],b[1]]])
        self.assertEqual([x['provenance'] for x in result['verifiedMessages']],
                         ['unknown','unknown','matched','matched'])
        with self.lib.open(self.scope) as store:
            with store.db:
                store.db.execute('DELETE FROM memory_provenance WHERE id=?',(b[1],))
        result=self.report()
        self.assertEqual(result['messageIssues'][0]['reason'],'snapshot')
        self.assertEqual(result['exactRepeats'],[[a[0],b[0]]])

    def test_sealed_receipt_with_no_cluster(self):
        self.server.conversations.close()
        from dream_audit import _key
        with self.server.conversations.db(self.scope) as db:
            self.server.conversations.queue(db,'c','0','hi')
            key=_key('c/0/user/1')
            db.execute("UPDATE outbox SET state='sealed',receipt=?",(key,))
        issue=self.report()['messageIssues'][0]
        self.assertEqual(issue['missingClusters'],[key])
        self.assertEqual(issue['reason'],'missing_cluster')

    def test_import_source_and_missing_receipts(self):
        keys=self.raw('hello'*40, imported=True)
        self.assertFalse(self.report()['messageIssues'])
        with self.lib.open(self.scope) as store:
            with store.db:
                store.db.execute("UPDATE memories SET source='wrong' WHERE id=?",(keys[1],))
        self.assertEqual(self.report()['messageIssues'][0]['reason'],'source')
        with self.server.conversations.db(self.scope) as db:
            db.execute('DELETE FROM outbox')
        self.assertEqual(set(self.report()['unverified']),set(keys))

    @patch('dream_work.propose')
    def test_bad_receipt_not_sent_or_paired(self, proposal):
        ids=self.raw('sensitive example')
        with self.server.conversations.db(self.scope) as db:
            db.execute("UPDATE outbox SET receipt=? WHERE role='assistant'", (self.ids[0],))
        self.settings.update(structural=False,semantic=True)
        with patch.object(self.work,'resolve',return_value=('local','','test')):
            proposal.return_value=({'groups':[]},{})
            report=self.report()
        self.assertNotIn('sensitive example',proposal.call_args.args[-1])
        self.assertEqual(report['pairs'],[])
        self.assertEqual(report['messageIssues'][0]['reason'],'receipt')

    def test_decode_failure_and_yield(self):
        self.raw('private')
        with patch.object(self.lib.store_type,'recall',side_effect=ValueError('failure')):
            result=self.report()
        self.assertEqual([x['reason'] for x in result['messageIssues']],['unreadable']*2)
        from dream_audit import YieldAudit
        with patch('dream_work.audit',side_effect=YieldAudit):
            self.assertIn('Yielded',self.work.run(self.settings,lambda:False))
        self.assertEqual(result,json.loads(self.plan.read_text()))

    def test_busy_while_a_continuation_is_pending(self):
        self.assertFalse(self.work.busy())
        with self.server.conversations.db(self.scope) as db:
            db.execute("UPDATE turns SET continuation='pending' WHERE id='1'")
        # The row is complete, but the host-owned continuation has not run yet:
        # dream work must not start on top of it.
        self.assertTrue(self.work.busy())
        with self.server.conversations.db(self.scope) as db:
            db.execute("UPDATE turns SET continuation='failed' WHERE id='1'")
        self.assertFalse(self.work.busy())

    def test_shadow(self):
        with self.lib.open(self.scope) as store:
            before=store.hashes()
        self.assertFalse(self.work.busy())
        # Delivered receipts alone are not associative evidence.
        self.work.run(self.settings,lambda:False)
        self.assertEqual(json.loads(self.plan.read_text())['pairs'], [])
        # Independent confirmations in separate turns can suggest a pair.
        for turn in ('0', '1'):
            self.server.conversations.record_confirmation(self.scope, 'c', turn, self.ids)
        self.work.run(self.settings,lambda:False)
        report=json.loads(self.plan.read_text())
        self.assertEqual(report['pairs'],[[*sorted(self.ids),2]])
        self.assertEqual(len(report['structural']),0)
        if self.lib.associations is not None:
            self.assertEqual(report['associations'], {'edges': 1, 'confirmedEdges': 1})
            with self.lib.open(self.scope) as store:
                entries = self.lib.associations.all_entries(store)
            self.assertEqual(len(entries), 1)
            self.assertEqual((entries[0]['used'], entries[0]['confirmed']), (2, 2))
        self.assertNotIn('example memory',self.plan.read_text())
        if sys.platform != 'win32':
            self.assertEqual(self.plan.stat().st_mode & 0o777,0o600)
        with self.lib.open(self.scope) as store:
            self.assertEqual(before,store.hashes())
        self.work.run(self.settings,lambda:True)
        self.assertEqual(report,json.loads(self.plan.read_text()))

    @patch('dream_work.propose')
    def test_permission_and_aliases(self,model):
        self.settings['semantic']=True
        card=dict(id='a'*32,cli='oh-my-pi',endpoint='e',model='m')
        self.server.presets.get.return_value=card
        self.server.openai_providers.agent_snapshot.return_value=({'baseUrl':'https://example.invalid'},'test')
        runtime=self.server.agents.card_runtime.return_value
        runtime.memory_destination.return_value=('dest','provider')
        runtime.config=dict(endpoint='https://example.invalid',model='m')
        self.lib.memory_access=Mock()
        self.lib.memory_access.allowed.return_value=False
        with self.assertRaises(InputError):
            self.work.run(self.settings,lambda:False)
        model.assert_not_called()
        self.lib.memory_access.allowed.assert_called_once_with('dest',card_id=card['id'])
        self.lib.memory_access.allowed.return_value=True
        model.return_value=({'groups':[['m0','m1']]},{})
        self.work.run(self.settings,lambda:False)
        self.assertEqual(json.loads(self.plan.read_text())['semantic'],[sorted(self.ids)])
        model.return_value=({'groups':[['m0','alien']]},{})
        with self.assertRaises(InputError):
            self.work.run(self.settings,lambda:False)

    def test_native_message_inspection(self):
        text = '星'*1500
        ids = self.raw(text)
        self.report()
        for key in ids[1:]:
            message = self.lib.inspect(self.scope, key)['message']
            self.assertEqual(message['text'], text)
            self.assertEqual([part['id'] for part in message['parts']], ids[1:])

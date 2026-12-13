import json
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

    def test_parts_and_missing_tail(self):
        from dream_work import original_parts
        with self.server.conversations.db(self.scope) as db:
            text='星'*1500
            db.execute("update turns set answer=? where id='0'",(text,))
            self.server.conversations.queue(db,'c','0','hi',text)
            db.execute("update outbox set state='sealed',receipt=id")
            self.assertTrue(all(ok for _,ok in original_parts(db)))
            db.execute("delete from outbox where part=2")
            self.assertFalse(all(ok for _,ok in original_parts(db)))

    def test_shadow(self):
        with self.lib.open(self.scope) as store:
            before=store.hashes()
        self.assertFalse(self.work.busy())
        self.work.run(self.settings,lambda:False)
        report=json.loads(self.plan.read_text())
        self.assertEqual(report['pairs'],[[*sorted(self.ids),2]])
        self.assertEqual(len(report['structural']),2)
        self.assertNotIn('example memory',self.plan.read_text())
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

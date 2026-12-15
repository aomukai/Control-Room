"""Disposable SQLite cells for environments without native Mycelium."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from conversations import SCHEMA, capture_parts
from dream_audit import audit, _key
from dream_recall import MAX_PLAN
from memories import Library, PROVENANCE_SCHEMA
from memory_access import MemoryAccess
from recall_tools import RecallTools

ACTIVE, OTHER = 'a'*32, 'b'*32
TEXT = ' start\n' + '星'*1500 + ' Assistant: end  '


class Cells:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.close = self.db.close

    def recall(self, key):
        return self.db.execute('SELECT * FROM memories WHERE id=?', (key,)).fetchone()


class Inspection(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        lib = self.lib = Library.__new__(Library)
        lib.root, lib.catalog, lib.attachments = root, root/'catalog.sqlite3', {}
        lib.store_type, lib.cell_bytes = Cells, 256
        with closing(sqlite3.connect(lib.catalog)) as db, db:
            db.executescript('''CREATE TABLE mycelia(id PRIMARY KEY,name,normalized_name);
                CREATE TABLE identities(id PRIMARY KEY,name);
                CREATE TABLE identity_bindings(scope PRIMARY KEY,identity);
                CREATE TABLE personal_ai(singleton PRIMARY KEY,scope,source_scope);''')
            for scope in (ACTIVE, OTHER):
                db.execute('INSERT INTO mycelia VALUES (?,?,?)', (scope, scope, scope))
                self.populate(scope, TEXT if scope == ACTIVE else 'private'*800)
        lib.start_personal_ai('Test', source_id=ACTIVE)
        self.access = MemoryAccess(lib.catalog)
        self.access.choose('one', 'cloud', 'allow', True)
        self.access.choose('two', 'cloud', 'deny', True)
        self.receipts = []
        self.plan = root/f'dream-plan-{ACTIVE}.json'
        self.ids = self.report['messageParts'][0]

    def populate(self, scope, text):
        with closing(Cells(self.lib.root/f'{scope}.sqlite3')) as store, store.db as db, \
                closing(sqlite3.connect(self.lib.root/f'chat-{scope}.sqlite3')) as history, history:
            db.executescript('''CREATE TABLE memories(id PRIMARY KEY,cluster,source,text,length,added_time,event_time);
                CREATE TABLE links(src,dst,relation);''' + PROVENANCE_SCHEMA)
            history.executescript(SCHEMA)
            history.execute("INSERT INTO chats VALUES ('c','title','now')")
            for turn in ('t', 'repeat'):
                history.execute("INSERT INTO turns(id,chat,created,question,core,state,capture) VALUES (?,'c','now',?,'test','complete',1)", (turn,text))
                raw = json.dumps(dict(scopeId=scope, conversationId='c', turnId=turn))
                history.execute('INSERT INTO turn_provenance VALUES (?,?)', (turn, raw))
                for i, chunk in enumerate(capture_parts(text), 1):
                    op = f'c/{turn}/user/{i}'
                    key, body = _key(op), 'User: '+chunk
                    history.execute("INSERT INTO outbox VALUES (?,?,'user',?,?,'sealed',NULL,?)", (op,turn,i,body,key))
                    db.execute('INSERT INTO memory_provenance VALUES (?,?)', (key,raw))
                    for n, cell in enumerate(self.lib.chunks(body)):
                        name = key if not n else f'{key}-{n:04d}'
                        db.execute("INSERT INTO memories VALUES (?,?,?,?,?,'now',NULL)",
                                   (name,key,'conversation/'+op,cell,len(cell.encode())))
            if scope == ACTIVE:
                self.report = dict(scope=scope, shadow=True, **audit(history,self.lib,store,scope,lambda:False))

    def inspect(self, key, card='one', scope=ACTIVE):
        tools = RecallTools(self.lib, scope, lambda ids, tool: self.receipts.append(ids),
                            permitted=lambda: self.access.allowed('cloud', card_id=card))
        return tools.call('inspect_memory', {'id':key})['memory']

    def test_upgrade_grants_and_reversible_recall(self):
        first, last = self.ids
        baseline = self.inspect(last)
        self.assertEqual(baseline['text'], 'User: '+list(capture_parts(TEXT))[1])
        self.assertEqual(self.receipts, [[last]])
        self.plan.write_text(json.dumps(self.report))
        for key in self.ids:
            result = self.inspect(key)
            assert isinstance(result, dict)
            self.assertNotIn('text', result)
            message = result['message']
            self.assertEqual(message['text'], TEXT)
            self.assertEqual(message['provenance']['turnId'], 't')
            self.assertEqual(self.receipts[-1], self.ids)
        before = list(self.receipts)
        with self.assertRaises(KeyError):
            self.inspect(first, scope=OTHER)
        self.assertEqual(self.receipts, before)
        with self.assertRaises(ValueError):
            self.inspect(first, card='two')
        self.assertEqual(self.receipts, before)
        self.plan.write_text('{}')
        self.assertEqual(self.inspect(last), baseline)

    def test_stale_corrupt_and_gap(self):
        first, last = self.ids
        baseline = self.inspect(last)
        for data in ('{', ' '*MAX_PLAN+'!', json.dumps(dict(self.report,scope=OTHER)),
                     json.dumps(dict(self.report,messageParts=[self.ids[::-1]]))):
            self.plan.write_text(data)
            self.assertEqual(self.inspect(last), baseline)
        self.plan.write_text(json.dumps(self.report))
        with self.lib.open(ACTIVE) as store, store.db as db:
            db.execute("UPDATE memories SET text='wrong' WHERE id=?", (first,))
        self.assertEqual(self.inspect(last), baseline)
        with closing(sqlite3.connect(self.lib.root/f'chat-{ACTIVE}.sqlite3')) as db, db:
            db.execute("UPDATE outbox SET state='queued' WHERE receipt=?", (last,))
        self.assertNotIn('message', self.inspect(first))

    def test_bounded_reads(self):
        reads = []
        class Counting(Cells):
            def recall(self, key):
                reads.append(key)
                return super().recall(key)
        self.lib.store_type = Counting
        self.plan.write_text(json.dumps(self.report))
        self.inspect(self.ids[-1])
        self.assertLessEqual(len(reads), 3*16)
        self.assertEqual({key.split('-')[0] for key in reads}, set(self.ids))

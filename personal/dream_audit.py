"""Read-only proof of raw message recovery. Never substitute transcript text for recall."""
from collections import defaultdict
from hashlib import sha256
import json
import re
import sqlite3

from conversations import capture_parts


class YieldAudit(Exception):
    pass


def _key(operation):
    return sha256(f'control-room-capture:{operation}'.encode()).hexdigest()[:32]


def _verify(library, store, key, source, snapshot, body, stop, decoded=None):
    chunks = list(library.chunks(body))
    try:
        cells = store.db.execute('SELECT id,source,reader FROM memories WHERE cluster=? ORDER BY id LIMIT ?',
                                 (key, len(chunks)+1)).fetchall()
        has_reader = True
    except sqlite3.OperationalError:
        cells = store.db.execute('SELECT id,source FROM memories WHERE cluster=? ORDER BY id LIMIT ?',
                                 (key, len(chunks)+1)).fetchall()
        has_reader = False
    if not cells:
        return 'missing_cluster'
    try:
        if library.provenance(store, [key]).get(key) != snapshot:
            return 'snapshot'
        if (has_reader and len(cells) == 1 and cells[0]['id'] == key
                and cells[0]['reader'] == getattr(library, 'cell_reader', None)):
            # One consolidated cell holds the whole logical memory.
            if cells[0]['source'] != source:
                return 'source'
            record = store.recall(key)
            if record['text'] != body:
                return 'content'
            if decoded is not None:
                decoded.append(record)
            return None
        if len(cells) != len(chunks):
            return 'cell_count'
        for n, row, expected in zip(range(len(cells)), cells, chunks):
            cell, origin = row[0], row[1]
            if stop():
                raise YieldAudit
            if cell != (key if not n else f'{key}-{n:04d}'):
                return 'cell_order'
            if origin != source:
                return 'source'
            # Store.recall verifies both the weight and decoded payload hashes.
            record = store.recall(cell)
            if record['text'] != expected:
                return 'content'
            if decoded is not None:
                decoded.append(record)
    except (ValueError, KeyError, RuntimeError, TypeError):
        return 'unreadable'
    return None


def audit(db, library, store, scope, stop):
    """Stream one turn at a time. Output opaque references, never plaintext or claim hashes."""
    verified, issues, excluded, expected_ids = [], [], set(), set()
    repeats = defaultdict(list)
    # Do not pin a history read lock while decoding model weights.
    turns = db.execute('''SELECT t.id FROM turns t
        WHERE t.state!='running' AND ((t.capture=1 AND t.state='complete') OR EXISTS
        (SELECT 1 FROM outbox o WHERE o.turn=t.id AND o.role IN ('user','assistant')))
        ORDER BY t.rowid''').fetchall()
    for (turn,) in turns:
        if stop():
            raise YieldAudit
        row = db.execute('''SELECT t.chat,t.question,t.answer,k.kind,p.snapshot FROM turns t
            LEFT JOIN chat_kinds k ON k.id=t.chat LEFT JOIN turn_provenance p ON p.turn=t.id
            WHERE t.id=?''', (turn,)).fetchone()
        if row is None:
            raise YieldAudit
        chat, question, answer, kind, raw = row
        try:
            snapshot = json.loads(raw) if raw is not None else None
        except ValueError:
            snapshot = False
        binding = {'scopeId': scope, 'conversationId': chat, 'turnId': turn}
        bad_snapshot = raw is not None and (not isinstance(snapshot, dict) or
                        any(snapshot.get(k) != v for k,v in binding.items()))
        prefix = 'chatgpt-import' if kind == 'chatgpt-import' else 'conversation'
        for role, text in (('user', question), ('assistant', answer)):
            rows = db.execute('''SELECT part,id,state,receipt,body FROM outbox
                                 WHERE turn=? AND role=? ORDER BY part''', (turn,role)).fetchall()
            if not text and not rows:
                continue
            parts = list(capture_parts(text or ''))
            ops = [f'{chat}/{turn}/{role}/{i}' for i in range(1,len(parts)+1)]
            keys = [_key(op) for op in ops]
            expected_ids.update(keys)
            ref = {'turn':turn, 'role':role}
            error = 'snapshot' if bad_snapshot else None
            if len(parts) != len(rows):
                error = 'missing_or_extra_part'
            if not error:
                for i, (row, op, key, part) in enumerate(zip(rows,ops,keys,parts),1):
                    body = role.capitalize()+': '+part
                    if tuple(row) != (i, op, 'sealed', key, body):
                        error = 'receipt'
                        break
                    error = _verify(library, store, key, prefix+'/'+op, snapshot, body, stop)
                    if error:
                        break
            if error:
                excluded.update(keys)
                excluded.update(row[3] for row in rows if row[3])
                missing = [k for k in keys if not store.db.execute(
                    'SELECT 1 FROM memories WHERE cluster=? LIMIT 1', (k,)).fetchone()]
                issues.append(dict(ref, reason=error, expectedParts=keys, missingClusters=missing))
                continue
            verified.append(dict(ref, parts=keys, provenance='matched' if raw else 'unknown'))
            repeats[role, sha256(text.encode()).digest()].append(keys[0])
    # Find abandoned raw clusters even if every receipt is gone. Derived claims
    # and activity are not message fragments, regardless of turn identity.
    for key, source in store.db.execute('SELECT DISTINCT cluster,source FROM memories'):
        if stop():
            raise YieldAudit
        if key not in expected_ids and re.fullmatch(r'(conversation|chatgpt-import)/[^/]+/[^/]+/(user|assistant)/[0-9]+', source or ''):
            excluded.add(key)
            issues.append({'cluster':key, 'reason':'unbound_raw_part'})
    accepted = []
    for item in verified:
        if excluded.isdisjoint(item['parts']):
            accepted.append(item)
        else:
            excluded.update(item['parts'])
            issues.append({'turn':item['turn'], 'role':item['role'], 'reason':'conflicting_receipt'})
    heads = {item['parts'][0] for item in accepted}
    groups = [[k for k in group if k in heads] for group in repeats.values() if len(group)>1]
    return {'verifiedMessages': accepted, 'messageIssues': issues, 'unverified': sorted(excluded),
            'messageParts': [item['parts'] for item in accepted if len(item['parts'])>1],
            'exactRepeats': [g for g in groups if len(g)>1]}

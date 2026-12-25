"""Optional logical view for explicit inspection. A plan is a hint, never evidence."""
from contextlib import closing
import json
import re
import sqlite3

from conversations import capture_parts
from dream_audit import _key, _verify
from hooks import env_count
from memories import checked_database

# A plan is a hint, never evidence: bound the plan file read (configurable) but
# keep the 4-part capture protocol and its `[1-4]` raw source shape.
MAX_PLAN = env_count("CONTROL_ROOM_DREAM_RECALL_PLAN_BYTES", 2 ** 20)
MAX_PARTS = 4
RAW = re.compile(r'(conversation|chatgpt-import)/([^/]+)/([^/]+)/(user|assistant)/[1-4]')


def verified_message(library, store, scope, key, source):
    match = RAW.fullmatch(source or '')
    if not match:
        return None
    try:
        path = library.state_path(scope, 'plan')
        if not path.is_file() or path.stat().st_size > MAX_PLAN:
            return None
        with path.open('rb') as stream:
            data = stream.read(MAX_PLAN + 1)
        if len(data) > MAX_PLAN:
            return None
        plan = json.loads(data)
        if plan['scope'] != scope or plan['shadow'] is not True:
            return None
        candidate, = (m for m in plan['verifiedMessages'] if key in m['parts'])
        ids = candidate['parts']
        if not isinstance(ids, list) or not 2 <= len(ids) <= MAX_PARTS:
            return None
        if not set(ids).isdisjoint(plan['unverified']):
            return None
        groups = [g for g in plan['messageParts'] if not set(ids).isdisjoint(g)]
        if groups != [ids]:
            return None
        path = library.state_path(scope, 'chat')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.05)) as db:
            db.execute('BEGIN')
            # Older outboxes lack a turn index. Stop rather than scan indefinitely.
            budget = iter(range(1000))
            db.set_progress_handler(lambda: next(budget, None) is None, 1000)
            return _read(db, library, store, scope, candidate, *match.groups())
    except (OSError, sqlite3.Error, ValueError, TypeError, LookupError, RuntimeError):
        return None


def _read(db, library, store, scope, candidate, prefix, chat, turn, role):
    column = 'question' if role == 'user' else 'answer'
    row = db.execute(f'''SELECT t.{column}, k.kind, p.snapshot FROM turns t
        LEFT JOIN chat_kinds k ON k.id=t.chat LEFT JOIN turn_provenance p ON p.turn=t.id
        WHERE t.id=? AND t.chat=? AND t.state!='running'
        AND length(CAST(t.{column} AS BLOB))<=?
        AND (p.snapshot IS NULL OR length(CAST(p.snapshot AS BLOB))<=16384)''',
        (turn, chat, MAX_PARTS * 3960)).fetchone()
    if not row:
        return None
    text, kind, raw = row
    if (kind == 'chatgpt-import') != (prefix == 'chatgpt-import'):
        return None
    snapshot = json.loads(raw) if raw is not None else None
    binding = {'scopeId': scope, 'conversationId': chat, 'turnId': turn}
    if raw is not None and (not isinstance(snapshot, dict) or
                            any(snapshot.get(k) != v for k, v in binding.items())):
        return None
    chunks = list(capture_parts(text))
    ops = [f'{chat}/{turn}/{role}/{i}' for i in range(1, len(chunks)+1)]
    ids = [_key(op) for op in ops]
    if candidate != dict(turn=turn, role=role, parts=ids, provenance='matched' if raw else 'unknown'):
        return None
    placeholders = ','.join('?' for _ in ids)
    rows = db.execute(f'''SELECT turn,role,part,id,state,receipt,substr(CAST(body AS BLOB),1,4097)
        FROM outbox WHERE (turn=? AND role=?) OR receipt IN ({placeholders})
        ORDER BY part LIMIT ?''', (turn, role, *ids, len(ids)+1)).fetchall()
    if len(rows) != len(ids):
        return None
    parts, recovered = [], []
    label = role.capitalize() + ': '
    for i, (row, op, key, chunk) in enumerate(zip(rows, ops, ids, chunks), 1):
        body = label + chunk
        if row != (turn, role, i, op, 'sealed', key, body.encode()):
            return None
        source = prefix + '/' + op
        cells = []
        if _verify(library, store, key, source, snapshot, body, lambda: False, cells):
            return None
        payload = ''.join(cell['text'] for cell in cells)[len(label):]
        recovered.append(payload)
        parts.append(dict(id=key, source=source, createdAt=cells[0]['added_time'],
                          eventTime=cells[0]['event_time'], characters=len(payload)))
    return dict(**binding, role=role, text=''.join(recovered), provenance=snapshot, parts=parts)

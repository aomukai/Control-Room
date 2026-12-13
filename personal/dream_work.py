"""Produce advisory sidecars. No rewriting or reinforcement of primary memories."""
from collections import Counter, defaultdict
from hashlib import sha256
from conversations import capture_parts
from itertools import combinations
import json
import os
from pathlib import Path
import time
import tempfile
from datetime import datetime, timezone
from dream_models import propose
from memories import InputError


def original_parts(db):
    """Only raw message parts are consecutive; derived claims are independent."""
    messages = defaultdict(list)
    rows = db.execute("""SELECT turn,role,part,receipt,state,body FROM outbox
                         WHERE role IN ('assistant','user') ORDER BY turn,role,part""")
    for turn,role,part,receipt,state,body in rows:
        messages[turn,role].append((part,receipt,state,body))
    for (turn,role), rows in messages.items():
        value = db.execute('SELECT question,answer FROM turns WHERE id=?',(turn,)).fetchone()
        text = value[role=='assistant'] if value else None
        expected = [role.capitalize()+': '+part for part in capture_parts(text or '')]
        ok = (len(expected)==len(rows) and all(n==index and state=='sealed' and key and body==expected[index-1]
              for index,(n,key,state,body) in enumerate(rows,1)))
        yield [(key, body) for _,key,_,body in rows], bool(ok)


class DreamWork:
    def __init__(self, server):
        self.server = server

    def busy(self):
        s = self.server
        mind = s.library.personal_ai()
        if not mind:
            return True
        with s.simple_chat._live_lock:
            if s.simple_chat._live:
                return True
        with s.conversations.db(mind['id']) as db:
            return any(db.execute(sql).fetchone() for sql in (
                "SELECT 1 FROM turns WHERE state='running' LIMIT 1",
                "SELECT 1 FROM outbox WHERE state='queued' LIMIT 1",
                "SELECT 1 FROM processing_jobs WHERE state IN ('queued','review') LIMIT 1"))

    def resolve(self, card_id):
        from acp_runtime import omp_card
        s = self.server
        card = s.presets.get(card_id)
        if not omp_card(card):
            raise InputError('Select a saved endpoint card for dreaming.')
        endpoint, key = s.openai_providers.agent_snapshot(card['endpoint'])
        runtime = s.agents.card_runtime(card, required=False)
        dest = runtime.memory_destination('configured')
        if (runtime.config.get('endpoint') != endpoint['baseUrl'] or runtime.config.get('model') != card['model']
                or not dest or not s.library.memory_access.allowed(dest[0], card_id=card_id)):
            raise InputError('Dreaming needs remembered memory access for this card and destination.')
        return endpoint['baseUrl'], key or '', card['model']

    def cards(self):
        return [{'id': c['id'], 'name': c['name']} for c in self.server.presets.list()
                if c.get('endpoint') and c.get('model') and (c['cli']=='oh-my-pi' or (c['cli'] or '').startswith('omp-model-'))]

    def run(self, settings, should_yield):
        s = self.server
        scope = s.library.personal_ai()['id']
        last_check = 0
        def interrupted(force=True):
            nonlocal last_check
            if not force and time.monotonic() - last_check < .1:
                return False
            last_check = time.monotonic()
            return should_yield() or (s.library.personal_ai() or {}).get('id') != scope
        if interrupted():
            return 'Yielded to foreground activity.'
        # A bounded recent window, rather than reinforcing our own proposed groups.
        with s.conversations.db(scope) as db:
            traces = [json.loads(row[0]) for row in db.execute(
                "SELECT evidence FROM turns WHERE state='complete' ORDER BY rowid DESC LIMIT 128")]
            originals = list(original_parts(db)) if settings['structural'] or settings['semantic'] else []
        report = {'scope': scope, 'created': datetime.now(timezone.utc).isoformat(), 'shadow': True}
        stats = []
        samples = {}
        with s.library.open(scope) as store:
            db = store.db
            skipped = {key for rows,ok in originals if not ok or len(rows)>1 for key,_ in rows}
            if settings['structural']:
                bundles = {}
                gaps = set()
                joins = []
                for cluster, count in db.execute('SELECT cluster,count(*) FROM memories GROUP BY cluster HAVING count(*)>1'):
                    if interrupted(False):
                        return 'Yielded during structural scan.'
                    ids = [row[0] for row in db.execute('SELECT id FROM memories WHERE cluster=? ORDER BY id',(cluster,))]
                    if ids == [cluster]+[f'{cluster}-{n:04d}' for n in range(1,count)]:
                        bundles[cluster] = ids
                    else:
                        gaps.add(cluster)
                for rows,ok in originals:
                    if interrupted(False):
                        return 'Yielded during fragment validation.'
                    for key,body in rows:
                        hashes = [r[0] for r in db.execute('SELECT payload_hash FROM memories WHERE cluster=? ORDER BY id',(key,))]
                        if not ok or hashes != [sha256(c.encode()).hexdigest() for c in s.library.chunks(body)]:
                            gaps.update(k for k,_ in rows if k)
                            break
                    else:
                        if len(rows)>1 and not any(k in gaps for k,_ in rows):
                            joins.append([k for k,_ in rows])
                skipped.update(gaps)
                report['structural'] = {k:v for k,v in bundles.items() if k not in gaps}
                report['messageParts'] = joins
                report['unverified'] = sorted(gaps)
                stats.append(f'{len(joins)} message joins, {len(gaps)} unverified entries')
                stats.append(f"{len(report['structural'])} multi-cell entries")
            if settings['associative']:
                counts = Counter()
                for trace in traces:
                    if interrupted(False):
                        return 'Yielded during evidence scan.'
                    if not isinstance(trace,list) or not 2 <= len(trace) <= 64:
                        continue
                    members = {row[0] for row in db.execute('SELECT id FROM memories WHERE id=cluster AND id IN ('+
                               ','.join('?' for _ in trace)+')',trace)}
                    counts.update(combinations(sorted(members),2))
                report['pairs'] = [[a,b,n] for (a,b),n in counts.most_common(512) if n >= 2]
                stats.append(f"{len(report['pairs'])} repeated same-turn pairs (not proven relevance)")
            if settings['semantic']:
                # No arbitrary truncation: skip long entries and multipart source fragments.
                for row in db.execute('SELECT id FROM memories WHERE id=cluster ORDER BY added_time DESC,id LIMIT 128'):
                    if row[0] in skipped:
                        continue
                    if interrupted():
                        return 'Yielded before model request.'
                    text = s.library.entry(store, store.recall(row[0]))['text']
                    if len(text)<=384:
                        samples[row[0]] = text
                    if len(samples)==12:
                        break
        if settings['semantic'] and samples:
            aliases = {f'm{i}': key for i,key in enumerate(samples)}
            endpoint, secret, model = self.resolve(settings['cardId'])
            if interrupted() or self.busy():
                return 'Yielded before model request.'
            plan, usage = propose(endpoint, secret, model, 'Propose groups likely to be needed together. '
                'Return {"groups":[["m0","m1"]]} using supplied labels only. Omit unrelated records. Data: '+
                json.dumps({alias:samples[key] for alias,key in aliases.items()},ensure_ascii=False))
            if interrupted():
                return 'Yielded after model request.'
            groups=[]
            for group in plan['groups']:
                if not all(label in aliases for label in group):
                    raise InputError('Unknown memory label from model.')
                ids=sorted({aliases[label] for label in group})
                if len(ids)>1 and ids not in groups:
                    groups.append(ids)
            report.update(semantic=groups, cardId=settings['cardId'], usage=usage)
            stats.append(f'{len(groups)} model suggestions')
        if interrupted():
            return 'Yielded before publishing.'
        root = Path(s.library.root)
        with tempfile.NamedTemporaryFile('w', dir=root, delete=False) as temp:
            path = Path(temp.name)
            json.dump(report, temp)
        try:
            if interrupted():
                return 'Yielded before publishing.'
            os.replace(path, root/f'dream-plan-{scope}.json')
        finally:
            path.unlink(missing_ok=True)
        return ', '.join(stats) or 'No eligible memories yet.'

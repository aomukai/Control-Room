"""Produce advisory sidecars. No rewriting or reinforcement of primary memories."""
from collections import Counter
from dream_audit import audit, YieldAudit
from itertools import combinations
from storage_authority import activity
import json
import os
from pathlib import Path
import time
import tempfile
from datetime import datetime, timezone
from dream_models import propose
from hooks import env_count
from memories import InputError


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
                # A turn whose row is complete but whose host-owned continuation
                # is still to run is not finished either.
                "SELECT 1 FROM turns WHERE state='running' OR continuation='pending' LIMIT 1",
                "SELECT 1 FROM outbox WHERE state='queued' LIMIT 1",
                "SELECT 1 FROM processing_jobs WHERE state IN ('queued','review') LIMIT 1"))

    def resolve(self, card_id):
        from acp_runtime import omp_card
        s = self.server
        card = s.presets.get(card_id)
        if not omp_card(card):
            raise InputError('Select a saved endpoint card for dreaming.')
        endpoint, key = s.openai_providers.agent_snapshot(card['endpoint'])
        return endpoint['baseUrl'], key or '', card['model']

    def cards(self):
        return [{'id': c['id'], 'name': c['name']} for c in self.server.presets.list()
                if c.get('endpoint') and c.get('model') and (c['cli']=='oh-my-pi' or (c['cli'] or '').startswith('omp-model-'))]

    def run(self, settings, should_yield):
        with activity(self.server.library):
            return self._guarded_run(settings, should_yield)

    def _guarded_run(self, settings, should_yield):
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
        report = {'scope': scope, 'created': datetime.now(timezone.utc).isoformat(), 'shadow': True}
        stats = []
        samples = {}
        with s.library.open(scope) as store:
            db = store.db
            if not any(settings[k] for k in ('structural','semantic','associative')):
                return 'No strategy enabled.'
            try:
                with s.conversations.db(scope) as history:
                    checked = audit(history, s.library, store, scope, lambda: interrupted(False))
            except YieldAudit:
                return 'Yielded during message verification.'
            skipped = set(checked['unverified'])
            report['messageIssues'] = checked['messageIssues']
            stats.append(f"{len(checked['verifiedMessages'])} verified messages, {len(checked['messageIssues'])} issues")
            if settings['structural']:
                report.update(checked)
                bundles = {}
                gaps = set(skipped)
                for cluster, count in db.execute('SELECT cluster,count(*) FROM memories GROUP BY cluster HAVING count(*)>1'):
                    if interrupted(False):
                        return 'Yielded during structural scan.'
                    ids = [row[0] for row in db.execute('SELECT id FROM memories WHERE cluster=? ORDER BY id',(cluster,))]
                    if ids == [cluster]+[f'{cluster}-{n:04d}' for n in range(1,count)]:
                        bundles[cluster] = ids
                    else:
                        gaps.add(cluster)
                skipped.update(gaps)
                report['structural'] = {k:v for k,v in bundles.items() if k not in gaps}
                report['unverified'] = sorted(gaps)
                stats.append(f"{len(checked['messageParts'])} joins, {len(checked['exactRepeats'])} exact repeat groups")
                stats.append(f"{len(report['structural'])} multi-cell entries")
            if settings['associative']:
                # Delivered receipts are not relevance labels: a composite that
                # returned its own members must never reinforce its group.
                # Only independently confirmed same-turn co-occurrences count.
                turns = env_count("CONTROL_ROOM_DREAM_ASSOCIATIVE_TURNS", 128)
                minimum = env_count("CONTROL_ROOM_DREAM_ASSOCIATION_MIN", 2)
                max_pairs = env_count("CONTROL_ROOM_DREAM_ASSOCIATION_PAIRS", 512)
                counts = Counter()
                confirmed = {}
                with s.conversations.db(scope) as history:
                    for turn, memory in history.execute(
                            """SELECT memory_events.turn, memory_events.memory FROM memory_events
                               JOIN turns ON turns.id=memory_events.turn
                               WHERE memory_events.kind='confirmed' AND turns.state='complete'
                                 AND memory_events.turn IN (
                                     SELECT id FROM turns WHERE state='complete' ORDER BY rowid DESC LIMIT ?)""",
                            (turns,)):
                        if interrupted(False):
                            return 'Yielded during evidence scan.'
                        confirmed.setdefault(turn, set()).add(memory)
                for members in confirmed.values():
                    if interrupted(False):
                        return 'Yielded during evidence scan.'
                    members = sorted(members - skipped)
                    if len(members) < 2:
                        continue
                    known = {row[0] for row in db.execute(
                        'SELECT id FROM memories WHERE id IN (' + ','.join('?' for _ in members) + ')',
                        members)}
                    counts.update(combinations(sorted(known), 2))
                report['pairs'] = [[a,b,n] for (a,b),n in counts.most_common(max_pairs) if n >= minimum]
                stats.append(f"{len(report['pairs'])} independently confirmed same-turn pairs")
                if getattr(s.library, 'associations', None) is not None:
                    from memory_associations import ASSOCIATION_HALF_LIFE_DAYS, sync_store
                    if interrupted(False):
                        return 'Yielded during association rebuild.'
                    result = sync_store(s.library, scope, store, apply=True,
                                        now=report['created'],
                                        decay_half_life_days=ASSOCIATION_HALF_LIFE_DAYS)
                    report['associations'] = {
                        'edges': len(result['edges']),
                        'confirmedEdges': sum(1 for edge in result['edges'] if edge['confirmed']),
                    }
                    stats.append(f"{len(result['edges'])} association edges")
                else:
                    report['associations'] = None
            if settings['semantic']:
                candidates = env_count("CONTROL_ROOM_DREAM_SEMANTIC_CANDIDATES", 128)
                max_chars = env_count("CONTROL_ROOM_DREAM_SEMANTIC_CHARS", 384)
                max_samples = env_count("CONTROL_ROOM_DREAM_SEMANTIC_SAMPLES", 12)
                skipped.update(k for group in checked['messageParts'] for k in group)
                # No arbitrary truncation: skip long entries and multipart source fragments.
                for row in db.execute('SELECT id FROM memories WHERE id=cluster ORDER BY added_time DESC,id LIMIT ?',
                                      (candidates,)):
                    if row[0] in skipped:
                        continue
                    if interrupted():
                        return 'Yielded before model request.'
                    text = s.library.entry(store, store.recall(row[0]))['text']
                    if len(text)<=max_chars:
                        samples[row[0]] = text
                    if len(samples)==max_samples:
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
            os.replace(path, s.library.state_path(scope, 'plan'))
        finally:
            path.unlink(missing_ok=True)
        return ', '.join(stats) or 'No eligible memories yet.'

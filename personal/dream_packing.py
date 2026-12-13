"""Offline layout experiment. Run with the Mycelium Python and single-thread BLAS.
--prompt prints the planning request; otherwise stdin is a JSON name -> plan map.
"""
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import statistics
import sys
from time import perf_counter_ns


CELLS = {
    'mer': 'Mercury is the innermost rocky planet.',
    'cache': 'A cache hit avoids a backing store read.',
    'jup': 'Jupiter is the largest gas giant.',
    'old': 'A 1990 classroom chart lists Pluto as the ninth planet.',
    'ven': 'Venus is a rocky planet with a dense atmosphere.',
    'tea': 'The recipe calls for steeping tea in hot water.',
    'ura': 'Uranus is an ice giant with a tilted axis.',
    'index': 'A database index can speed up lookups.',
    'earth': 'Earth is the third planet and has one moon.',
    'new': 'Since the 2006 classification change Pluto is a dwarf planet.',
    'sat': 'Saturn is a gas giant with prominent rings.',
    'queue': 'A FIFO queue serves the oldest request first.',
    'mars': 'Mars is the fourth rocky planet.',
    'cer': 'Ceres is a dwarf planet in the asteroid belt.',
    'nep': 'Neptune is the outermost of the eight planets, an ice giant.',
    'bread': 'The bread recipe requires yeast and flour.',
}
CAP = 4
# Each row is a scripted joint access, not a sample of user behavior.
TRAIN = ('mer ven earth mars', 'earth mars', 'jup sat ura nep', 'ura nep',
         'old new', 'new cer', 'cache queue index', 'cache index', 'bread tea')
# A fixed external router gives one seed. Return the entire containing block.
# The seed counts in the score. No probe is used to build a layout.
PROBES = {
    'inner pair': ('mer', 'mer ven'),
    'rocky planets': ('mars', 'mer ven earth mars'),
    'gas giants': ('sat', 'jup sat'),
    'outer planets': ('nep', 'jup sat ura nep'),
    '1990 chart only': ('old', 'old'),
    'Pluto today only': ('new', 'new'),
    'classification history': ('old', 'old new'),
    'dwarf examples': ('cer', 'cer new'),
    'lookup optimizations': ('index', 'index cache'),
    'FIFO only': ('queue', 'queue'),
    'recipes': ('tea', 'tea bread'),
    'adjacent across asteroid belt': ('mars', 'mars jup'),
}


def model_prompt() -> str:
    return ('Group related memory IDs for joint retrieval. Keep historical and current '
            'claims intact as separate IDs. Include each ID exactly once, in nonempty '
            f'groups of at most {CAP}. Reply in <=1000 tokens with only valid JSON, '
            'no markdown or commentary. Shape: {"groups":[["id","id"],["id"]]}. '
            'Use actual IDs from this map: ' + json.dumps(CELLS))


def _reader():
    root = Path(__file__).resolve().parents[1]
    source = os.getenv('CONTROL_ROOM_MYCELIUM_SOURCE')
    paths = [Path(source).expanduser()] if source else [
        root / 'dependencies/mycelium', root.parent / 'Mycelium',
        Path.home() / 'Ninereeds/Mycelium']
    for path in paths:
        if (path / 'mycelium/memory.py').is_file():
            sys.path.insert(0, str(path.resolve()))
            try:
                memory = importlib.import_module('mycelium.memory')
            finally:
                sys.path.pop(0)
            if not memory.__file__ or Path(memory.__file__).resolve() != (path / 'mycelium/memory.py').resolve():
                raise ImportError('Different Mycelium reader already imported')
            return memory
    raise ImportError('Set CONTROL_ROOM_MYCELIUM_SOURCE to the Mycelium checkout')


def _validate(plan):
    groups = plan.get('groups') if isinstance(plan, dict) else None
    if not isinstance(groups, list) or not all(
            isinstance(g, list) and 1 <= len(g) <= CAP and
            all(isinstance(i, str) for i in g) for g in groups):
        raise ValueError('Expected groups of one to four string IDs')
    if sorted(i for g in groups for i in g) != sorted(CELLS):
        raise ValueError('Each synthetic ID must occur exactly once')
    return [g.copy() for g in groups]


def _cluster(plans=()):
    traces = [set(row.split()) for row in TRAIN]
    votes = [set(g) for plan in plans for g in plan]

    def score(a, b):
        hits = sum(a in t and b in t for t in traces)
        return hits + sum(a in g and b in g for g in votes)

    remaining = list(CELLS)
    groups = []
    while remaining:
        group = [remaining.pop(0)]
        while remaining and len(group) < CAP:
            scores = [sum(score(a, b) for a in group) for b in remaining]
            if not max(scores):
                break
            group.append(remaining.pop(scores.index(max(scores))))
        groups.append(group)
    return groups


def _digest(weights):
    return hashlib.sha256(b''.join(weights[i] for i in CELLS)).hexdigest()


def _measure(db, memory, learned, groups):
    db.execute('CREATE TABLE blocks (id INTEGER PRIMARY KEY, manifest TEXT, weights BLOB)')
    db.execute('CREATE TABLE routes (seed TEXT PRIMARY KEY, block INTEGER) WITHOUT ROWID')
    for n, group in enumerate(groups):
        manifest = [(i, learned[i][1], len(learned[i][0])) for i in group]
        db.execute('INSERT INTO blocks VALUES(?,?,?)',
                   (n, json.dumps(manifest), b''.join(learned[i][0] for i in group)))
        db.executemany('INSERT INTO routes VALUES(?,?)', [(i, n) for i in group])
    db.commit()

    def fetch(seed):
        meta, blob = db.execute('SELECT manifest, weights FROM routes JOIN blocks '
                                'ON routes.block=blocks.id WHERE seed=?', (seed,)).fetchone()
        offset = 0
        rows = {}
        for i, length, size in json.loads(meta):
            rows[i] = (blob[offset:offset + size], length)
            offset += size
        if offset != len(blob):
            raise ValueError('Invalid block size')
        return rows, offset

    recovered = {}
    exact = 0
    for group in groups:
        rows, _ = fetch(group[0])
        for i, (weights, length) in rows.items():
            recovered[i] = weights
            exact += memory.recall(weights, length) == CELLS[i].encode()
    if recovered != {i: row[0] for i, row in learned.items()}:
        raise ValueError('Weight mismatch')

    def decode(seed):
        rows, size = fetch(seed)
        return {i: memory.recall(*args) for i, args in rows.items()}, size

    scores = {}
    times = []
    for label, (seed, target) in PROBES.items():
        gold = set(target.split())
        answers, size = decode(seed)
        for _ in range(5):
            start = perf_counter_ns()
            decode(seed)
            times.append((perf_counter_ns() - start) / 1000)
        correct = sum(i in gold and raw == CELLS[i].encode() for i, raw in answers.items())
        scores[label] = dict(seed=seed, expected=sorted(gold), returned=list(answers),
                             precision=correct / len(answers), coverage=correct / len(gold),
                             relevant_reads=len(gold.intersection(answers)),
                             cell_reads=len(answers), weight_bytes_read=size)
    means = {k: statistics.mean(s[k] for s in scores.values())
             for k in ('precision', 'coverage', 'cell_reads', 'weight_bytes_read')}
    hits = sum(s['relevant_reads'] for s in scores.values())
    extra = sum(s['cell_reads'] for s in scores.values()) - hits
    return dict(weights_identical=True, recall_amplification=extra / hits, groups=groups, blocks=len(groups), sqlite_bytes=len(db.serialize()),
                weight_sha256=_digest(recovered), fidelity=exact / len(CELLS),
                median_us=statistics.median(times), block_reads_per_probe=1,
                means=means, probes=scores)


def benchmark(plans: dict[str, dict]) -> dict:
    if not isinstance(plans, dict) or not all(isinstance(k, str) and k for k in plans):
        raise ValueError('Expected a name -> plan map')
    semantic = {'semantic:' + k: _validate(v) for k, v in plans.items()}
    ids = list(CELLS)
    layouts = {'baseline': [[i] for i in ids],
               'mechanical': [ids[n:n + CAP] for n in range(0, len(ids), CAP)],
               'co_retrieval': _cluster(), **semantic, 'hybrid': _cluster(semantic.values())}
    memory = _reader()
    learned = {i: memory.learn(text) for i, text in CELLS.items()}
    results = {}
    for name, groups in layouts.items():
        db = sqlite3.connect(':memory:')
        try:
            results[name] = _measure(db, memory, learned, groups)
        finally:
            db.close()
    return dict(reader=memory.READER, cells=len(ids), cap=CAP, training=list(TRAIN),
                weight_bytes=sum(len(row[0]) for row in learned.values()), layouts=results,
                assumptions=[
                    'One fit per cell. Mechanical packs insertion neighbors without compression. '
                    'SQLite image includes pages, manifests and routes, not process RAM or disk allocation.',
                    'Greedy insertion-order seeds/ties; sum pair co-access counts, stop at zero. '
                    'Hybrid adds one vote per supplied plan grouping a pair.',
                    'One known relevant seed, one logical block lookup, all members decoded. '
                    'Not physical IO or semantic search. Equal block budget, unequal bytes and cell reads.',
                    'Recall amplification = total irrelevant records read / total relevant records read (by ID).',
                    'Macro precision/coverage count exact relevant decodes over returned/expected IDs '
                    'including seed. Fidelity checks every cell. Scripted probes may overlap training topics.',
                    'Warm in-memory lookup through recall, one warmup then five timed runs per probe; '
                    'pooled median, no training, model or scoring cost. Tiny fixed workload, order effects possible.'
                ])


if __name__ == '__main__':
    print(model_prompt() if sys.argv[1:] == ['--prompt'] else json.dumps(benchmark(json.load(sys.stdin))))

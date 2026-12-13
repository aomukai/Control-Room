"""Controlled drift / feedback scenarios and disposable fixed-reader capacity sweep."""
from collections import deque
import numpy as np


def drift(window=8, support=3, feedback=False, scenario='shift'):
    # Deliberately adversarial: obsolete members keep appearing in expansions.
    contexts = {'planets':deque(maxlen=window), 'system':deque(maxlen=window)}
    old = {'Earth','Mars','Pluto'}
    current = {'Earth','Mars'}
    broad = current | {'Pluto','Oort','P9-hypothesis'}
    initial = [('planets',old)] * window
    if scenario == 'shift':
        trace = [('planets',current), ('system',broad)] * (2*window)
    elif scenario == 'stable':
        trace = [('planets',old)] * (2*window)
    else:
        raise ValueError('unknown scenario')
    def group(c):
        return {x for x in broad if sum(x in t for t in contexts[c]) >= support}
    extra = missing = hits = spurious = updates = churn = 0
    evicted = joined = None
    for i,(c,demand) in enumerate(initial + trace):
        before = group(c)
        # Oracle direct demand, plus automatic expansion of the Earth seed.
        retrieved = before | demand
        contexts[c].append(retrieved if feedback else demand)
        after = group(c)
        if i < window:
            continue
        extra += len(retrieved - demand)
        missing += len(demand - before)
        hits += len(demand)
        spurious += len((retrieved-demand) if feedback else ())
        churn += len(before ^ after)
        if c == 'planets':
            updates += 1
            if 'Pluto' not in after and evicted is None:
                evicted = updates
        elif 'Pluto' in after and joined is None:
            joined = updates
    return dict(window=window,support=support,feedback=feedback,scenario=scenario,
                extra_activations=extra,extra_per_relevant=extra/hits,unbundled_demand=missing,
                false_reinforcements=spurious,member_changes=churn,eviction_after_updates=evicted,
                broader_inclusion_after_updates=joined,final={k:sorted(group(k)) for k in contexts})


def capacity(trials=12):
    # Compare re-learning to concatenating fixed 96-byte cells. Not a production reader.
    # Same seed, normalized Gaussian keys, ridge coefficient and float32 weights.
    # A 256-byte alphabet is exercised by mixed UTF-8, repetitive and high entropy data.
    cases=[]
    for size in (96,192,384):
        payloads=[]
        for seed in range(trials):
            rng=np.random.default_rng(seed)
            corpus=('Pluto: dwarf planet. 水星/地球. ' * size).encode()
            raw=corpus.decode()[seed: ].encode()[:size].decode(errors='ignore').encode().ljust(size,b' ')
            payloads.extend([('mixed',raw),('repetitive',b'x'*size),('binary',rng.bytes(size)),
                             ('ascii',rng.integers(32,127,size,dtype=np.uint8).tobytes())])
        for width in (128,192,256,384,512):
            if width>size*4//3: continue
            x=np.random.default_rng(20260926).standard_normal((size,width))/width**0.5
            projection=x.T @ np.linalg.solve(x@x.T+1e-3*np.eye(size),np.eye(size))
            failures={k:0 for k,_ in payloads}
            for category,raw in payloads:
                y=np.eye(256)[np.frombuffer(raw,dtype=np.uint8)]
                weights=(projection@y).astype('<f4')
                decoded=(x@weights).argmax(axis=1).astype(np.uint8).tobytes()
                failures[category] += int(raw != decoded)
            cases.append(dict(bytes=size,width=width,parameters=width*256,relative_to_fixed=width/(128*(size//96)),
                              samples=len(payloads),failures=failures))
    return cases


if __name__=='__main__':
    import json
    print(json.dumps(dict(drift=[drift(w,s,f,c) for w,s in [(4,2),(8,3),(16,6)] for f in (False,True)
                                 for c in ('stable','shift')],capacity=capacity()),indent=2))

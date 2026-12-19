import json
import unittest
from unittest.mock import patch

import dream_packing as dream


def plan(*rows):
    return {'groups': [row.split() for row in rows]}


PLANS = {
    'history': plan('old new cer', 'mer ven earth mars', 'jup sat ura nep',
                    'cache index queue', 'bread tea'),
    'category': plan('old', 'new cer', 'mer ven', 'earth mars', 'jup sat',
                     'ura nep', 'cache index', 'queue', 'bread tea'),
}


class DreamPacking(unittest.TestCase):
    def test_prompt(self):
        prompt = dream.model_prompt()
        self.assertIn('<=1000', prompt)
        self.assertIn(json.dumps(dream.CELLS), prompt)
        for label in dream.PROBES:
            self.assertNotIn(label, prompt)

    def test_invalid_before_learning(self):
        ids = list(dream.CELLS)
        for groups in [[], [ids], [[]], [[1]], [[i] for i in ids[:-1]],
                       [[i] for i in ids] + [['old']], [[i] for i in ids[:-1] + ['unknown']]]:
            with self.assertRaises(ValueError):
                dream.benchmark({'bad': {'groups': groups}})

    def test_real_round_trip(self):
        try:
            memory = dream._reader()
        except ImportError as error:
            self.skipTest(str(error))
        with patch.object(memory, 'learn', wraps=memory.learn) as learn:
            report = dream.benchmark(PLANS)
            self.assertEqual(learn.call_count, len(dream.CELLS))
        layouts = json.loads(json.dumps(report, allow_nan=False))['layouts']
        self.assertEqual(set(layouts), {'baseline', 'mechanical', 'co_retrieval',
                                        'semantic:history', 'semantic:category', 'hybrid'})
        self.assertEqual(len({r['weight_sha256'] for r in layouts.values()}), 1)
        for result in layouts.values():
            self.assertTrue(result['weights_identical'])
            self.assertEqual(result['fidelity'], 1)
            self.assertGreater(result['sqlite_bytes'], report['weight_bytes'])
            self.assertGreater(result['median_us'], 0)
            probes = result['probes']
            self.assertEqual(set(probes), set(dream.PROBES))
            reads = hits = 0
            for row in probes.values():
                reads += len(row['returned'])
                hits += len(set(row['returned']) & set(row['expected']))
            self.assertAlmostEqual(result['recall_amplification'], (reads - hits) / hits)
        self.assertEqual(layouts['baseline']['recall_amplification'], 0)
        self.assertEqual(layouts['mechanical']['means']['cell_reads'], 4)
        history = layouts['semantic:history']['probes']
        self.assertEqual(history['classification history']['coverage'], 1)
        self.assertEqual(history['Pluto today only']['precision'], 1 / 3)
        self.assertEqual(layouts['semantic:category']['probes']['classification history']['coverage'], .5)

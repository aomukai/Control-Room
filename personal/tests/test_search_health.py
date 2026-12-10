"""Hermetic tests for the loud search health check (no network)."""

import unittest

import search_health
import web_search


class SearchHealthTest(unittest.TestCase):
    def _patch(self, mapping):
        original = web_search.search
        web_search.search = lambda query, count=6: mapping.get(query, [])
        self.addCleanup(lambda: setattr(web_search, "search", original))

    def test_all_expected_domains_pass(self):
        self._patch({
            "chiba flood 2026": [{"title": "x", "url": "https://en.wikipedia.org/wiki/2026_Chiba_flood", "snippet": ""}],
            "野田市 天気予報": [{"title": "y", "url": "https://weathernews.jp/x", "snippet": ""}],
            "python asyncio timeout": [{"title": "z", "url": "https://docs.python.org/3/x", "snippet": ""}],
        })
        self.assertEqual(search_health.check(), [])

    def test_zero_ghost_fails_loudly(self):
        self._patch({})  # every query returns no results
        failures = search_health.check()
        self.assertEqual(len(failures), len(search_health.CHECKS))
        self.assertTrue(all("ZERO-GHOST" in reason for _, _, reason, _ in failures))

    def test_junk_ghost_fails_loudly(self):
        junk = {"title": "junk", "url": "https://random-junk.example/x", "snippet": ""}
        self._patch({query: [junk] for query, _, _ in search_health.CHECKS})
        failures = search_health.check()
        self.assertEqual(len(failures), len(search_health.CHECKS))
        self.assertTrue(all("JUNK-GHOST" in reason for _, _, reason, _ in failures))


if __name__ == "__main__":
    unittest.main()

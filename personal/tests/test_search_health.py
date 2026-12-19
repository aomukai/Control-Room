"""Hermetic tests for the loud search health check (no network)."""

import unittest

import search_health
import web_search


class SearchHealthTest(unittest.TestCase):
    def _patch(self, mapping):
        original = web_search.search
        web_search.search = lambda query, count=6: mapping.get(query, [])
        self.addCleanup(lambda: setattr(web_search, "search", original))

    def _match(self, domain, position):
        hits = [{"title": "junk", "url": f"https://junk{i}.example/x", "snippet": ""} for i in range(1, position)]
        hits.append({"title": "real", "url": f"https://{domain}/x", "snippet": ""})
        return hits

    def test_all_expected_in_top_three_pass(self):
        self._patch({
            "chiba flood 2026": self._match("en.wikipedia.org", 1),
            "野田市 天気予報": self._match("weathernews.jp", 2),
            "python asyncio timeout": self._match("docs.python.org", 3),
        })
        report = search_health.check(verbose=False)
        self.assertTrue(report["healthy"])
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["checks"][0]["matched"], "en.wikipedia.org")
        self.assertEqual(report["checks"][1]["position"], 2)

    def test_zero_ghost_fails_loudly(self):
        self._patch({})  # every query returns no results
        report = search_health.check(verbose=False)
        self.assertEqual(len(report["failures"]), len(search_health.CHECKS))
        self.assertTrue(all("ZERO-GHOST" in c["reason"] for c in report["failures"]))

    def test_junk_ghost_fails_loudly(self):
        junk = {"title": "junk", "url": "https://random-junk.example/x", "snippet": ""}
        self._patch({query: [junk] for query, _, _ in search_health.CHECKS})
        report = search_health.check(verbose=False)
        self.assertEqual(len(report["failures"]), len(search_health.CHECKS))
        self.assertTrue(all("JUNK-GHOST" in c["reason"] for c in report["failures"]))

    def test_buried_ghost_fails_loudly(self):
        # an expected domain exists, but only below the top-N
        self._patch({"chiba flood 2026": self._match("en.wikipedia.org", search_health.TOP_N + 1)})
        report = search_health.check(verbose=False)
        chiba = next(c for c in report["failures"] if c["query"] == "chiba flood 2026")
        self.assertIn("BURIED-GHOST", chiba["reason"])


if __name__ == "__main__":
    unittest.main()

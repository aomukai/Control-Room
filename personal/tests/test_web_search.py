"""Tests for the plain card chat web-search pipeline (web_search.py).

Run with PYTHONPATH=personal python3 -m pytest personal/tests -q
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import unittest
from urllib.parse import parse_qs, urlparse

import web_search


class SearxStub:
    """A tiny stand-in for SearXNG: /search returns JSON, /page returns HTML."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/search":
                    query = parse_qs(parsed.query).get("q", [""])[0]
                    body = {
                        "query": query,
                        "results": [
                            {"title": f"Result A for {query}", "url": f"http://127.0.0.1:{outer.port}/page?a",
                             "content": "snippet a"},
                            {"title": "Result B", "url": f"http://127.0.0.1:{outer.port}/page?b",
                             "content": "snippet b"},
                            {"title": "bad", "url": "ftp://nope", "content": "ignore"},
                            {"title": "Result C", "url": f"http://127.0.0.1:{outer.port}/page?c",
                             "content": "snippet c"},
                            {"title": "Result D", "url": f"http://127.0.0.1:{outer.port}/page?d",
                             "content": "snippet d"},
                            {"title": "Result E", "url": f"http://127.0.0.1:{outer.port}/page?e",
                             "content": "snippet e"},
                        ],
                    }
                    raw = json.dumps(body).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif parsed.path == "/page":
                    html = (
                        "<html><head><title>t</title><style>.x{}</style></head>"
                        "<body><script>evil()</script><h1>Heading</h1>"
                        "<p>Readable body text for the fetched page.</p></body></html>"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class WebSearchTest(unittest.TestCase):
    def setUp(self):
        self.stub = SearxStub()
        self.addCleanup(self.stub.close)
        # The fixture deliberately hosts its public-page stand-ins on loopback.
        # Only permit that exact test server here. Production URL validation is
        # exercised independently, including redirect targets, in test_web_search_status.
        from unittest.mock import patch
        def fixture_address(host, port):
            self.assertEqual((host, port), ("127.0.0.1", self.stub.port))
            return host
        local_page = patch.object(web_search, "_public_address", side_effect=fixture_address)
        local_page.start()
        self.addCleanup(local_page.stop)
        import os
        self._old = os.environ.get("CONTROL_ROOM_SEARXNG_URL")
        os.environ["CONTROL_ROOM_SEARXNG_URL"] = self.stub.url
        self.addCleanup(self._restore)
        # force the SearXNG path (DDG is primary now) so these tests stay hermetic
        self._ddg = web_search._duckduckgo
        web_search._duckduckgo = lambda *a, **k: []
        self.addCleanup(lambda: setattr(web_search, "_duckduckgo", self._ddg))

    def _restore(self):
        import os
        if self._old is None:
            os.environ.pop("CONTROL_ROOM_SEARXNG_URL", None)
        else:
            os.environ["CONTROL_ROOM_SEARXNG_URL"] = self._old

    def test_search_parses_and_filters(self):
        results = web_search.search("hello world", count=5)
        self.assertEqual(len(results), 5)  # ftp result dropped, capped at 5
        for item in results:
            self.assertEqual(set(item), {"title", "url", "snippet"})
            self.assertTrue(item["url"].startswith("http"))

    def test_search_empty_query(self):
        self.assertEqual(web_search.search("   "), [])

    def test_fetch_strips_html(self):
        text = web_search.fetch(f"{self.stub.url}/page")
        self.assertIn("Readable body text", text)
        self.assertIn("Heading", text)
        self.assertNotIn("<script", text)
        self.assertNotIn("evil()", text)
        self.assertNotIn(".x{}", text)

    def test_excerpts_mark_character_and_byte_limits(self):
        from unittest.mock import patch
        for raw, limit, expected in [("abcd", 4, False), ("abcde", 4, True)]:
            with patch.object(web_search, "_page_get", return_value=(raw, "text/plain", False)), \
                    patch.object(web_search, "PAGE_TEXT_CHARS", limit):
                self.assertEqual(web_search.fetch_details("https://example.org"), ("abcd", "ok", expected))
        with patch.object(web_search, "FETCH_MAX_BYTES", 1):
            self.assertTrue(web_search.fetch_details(f"{self.stub.url}/page")[2])

    def test_fetch_rejects_non_http(self):
        self.assertEqual(web_search.fetch("ftp://example.com/x"), "")

    def test_search_and_fetch_assembles_sources(self):
        block, sources = web_search.search_and_fetch("python", results=5, pages=3)
        self.assertTrue(sources)
        for source in sources:
            self.assertIn(source["url"], block)
        self.assertIn("Readable body text", block)


class DuckDuckGoFallbackTest(unittest.TestCase):
    """The primary path: browser-impersonated DuckDuckGo HTML, parsed to results."""

    def test_parses_and_unwraps_results(self):
        html = (
            '<div class="result">'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org'
            '%2Fwiki%2F2026_Chiba_flood&rut=abc">2026 Chiba flood - Wikipedia</a>'
            '<a class="result__snippet" href="#">The August 2026 Chiba heavy rainfall.</a>'
            '</div>'
            '<a class="result__a" href="https://example.org/x">Second result</a>'
        )
        orig = web_search._http_get
        web_search._http_get = lambda url, **k: (html, "text/html")
        self.addCleanup(lambda: setattr(web_search, "_http_get", orig))
        hits = web_search._duckduckgo("chiba flood 2026", 5)
        self.assertEqual(hits[0]["url"], "https://en.wikipedia.org/wiki/2026_Chiba_flood")
        self.assertIn("Chiba flood", hits[0]["title"])
        self.assertIn("August 2026", hits[0]["snippet"])
        self.assertEqual(hits[1]["url"], "https://example.org/x")


if __name__ == "__main__":
    unittest.main()
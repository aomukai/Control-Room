"""Local web search + page fetch for the plain card chat.

Search resolves in two layers:
1. the Control Room's own SearXNG instance on the loopback interface, and
2. if that returns nothing (Throttled, blocked engines, etc.), a direct
   DuckDuckGo HTML fallback.

Both the fallback search and every page fetch go out through ``curl_cffi``
impersonating a real browser (Chrome TLS/HTTP2 fingerprint), because the plain
clients get CAPTCHA'd or served decoy pages by the big engines. When curl_cffi
is unavailable the code degrades to stdlib urllib (so it still runs anywhere);
curl_cffi is the recommended dependency.

Network access is deliberately narrow: only http/https, short timeouts, small
size caps. Search errors degrade to an empty result list rather than failing the
whole chat turn. The SearXNG endpoint comes from ``CONTROL_ROOM_SEARXNG_URL``
(default ``http://127.0.0.1:8888``).
"""

import json
import os
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import ProxyHandler, Request, build_opener

try:  # optional but strongly recommended: real-browser TLS impersonation
    from curl_cffi import requests as _cffi
except Exception:  # noqa: BLE001 — absence must not break the module
    _cffi = None

DEFAULT_SEARXNG = "http://127.0.0.1:8888"
SEARCH_RESULTS = 5
FETCH_PAGES = 3
FETCH_TIMEOUT = 15
FETCH_MAX_BYTES = 500 * 1024
PAGE_TEXT_CHARS = 4000
IMPERSONATE = "chrome"
DDG_HTML = "https://html.duckduckgo.com/html/"

_OPENER = build_opener(ProxyHandler({}))


class _TextExtractor(HTMLParser):
    """Collect human-readable text, dropping script/style/head markup."""

    _SKIP = {"script", "style", "head", "noscript", "template", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._depth = 0
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._depth += 1

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._depth:
            self._depth -= 1

    def handle_data(self, data):
        if self._depth == 0 and data.strip():
            self._parts.append(data)

    def text(self):
        return " ".join(" ".join(self._parts).split())


class _DDGParser(HTMLParser):
    """Pull (title, url, snippet) triples out of a DuckDuckGo HTML results page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self._mode = None
        self._href = ""
        self._buf = []

    @staticmethod
    def _real(href):
        """Unwrap DuckDuckGo's ``/l/?uddg=<target>`` redirect to the target URL."""
        if "uddg=" in href:
            parsed = urlparse(href if href.startswith("http") else "https:" + href)
            got = parse_qs(parsed.query).get("uddg")
            if got:
                return got[0]
        return href

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attrs = dict(attrs)
        classes = attrs.get("class") or ""
        if "result__a" in classes:
            self._mode, self._href, self._buf = "title", attrs.get("href", ""), []
        elif "result__snippet" in classes:
            self._mode, self._buf = "snippet", []

    def handle_data(self, data):
        if self._mode:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag != "a" or not self._mode:
            return
        text = " ".join("".join(self._buf).split())
        if self._mode == "title":
            self.results.append({"title": text, "url": self._real(self._href), "snippet": ""})
        elif self.results and not self.results[-1]["snippet"]:
            self.results[-1]["snippet"] = text
        self._mode, self._buf = None, []


def _searxng_url():
    url = os.environ.get("CONTROL_ROOM_SEARXNG_URL") or DEFAULT_SEARXNG
    return url.rstrip("/")


def _endpoint(url):
    """Return a url only if it is a plain http/https absolute URL."""
    try:
        parsed = urlparse(url)
    except (ValueError, TypeError):
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return url


def _bounded_read(response, limit=FETCH_MAX_BYTES):
    chunks, size = [], 0
    while True:
        block = response.read(64 * 1024)
        if not block:
            break
        size += len(block)
        chunks.append(block)
        if size >= limit:
            break
    return b"".join(chunks)[:limit]


def _http_get(url, *, accept="text/html"):
    """GET a URL, preferring curl_cffi browser impersonation. Returns (text, content_type) or (None, None)."""
    if _cffi is not None:
        try:
            response = _cffi.get(url, impersonate=IMPERSONATE, timeout=FETCH_TIMEOUT,
                                 headers={"Accept": accept, "Accept-Language": "en-US,en;q=0.9,ja;q=0.8"})
        except Exception:  # noqa: BLE001 — any transport error degrades to empty
            return None, None
        if response.status_code != 200:
            return None, None
        return response.text[:FETCH_MAX_BYTES], (response.headers.get("content-type") or "")
    try:
        response = _OPENER.open(
            Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; ControlRoom/1.0)",
                                  "Accept": accept, "Accept-Language": "en-US,en;q=0.9"}),
            timeout=FETCH_TIMEOUT,
        )
        with response:
            ctype = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or "utf-8"
            raw = _bounded_read(response)
    except (HTTPError, URLError, OSError, TimeoutError, ValueError, TypeError):
        return None, None
    return raw.decode(charset, "replace")[:FETCH_MAX_BYTES], ctype


def _searxng(query, count):
    text, _ = _http_get(f"{_searxng_url()}/search?q={quote(query)}&format=json",
                        accept="application/json")
    if not text:
        return []
    try:
        body = json.loads(text)
    except (ValueError, TypeError):
        return []
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list):
        return []
    out = []
    for item in results:
        if not isinstance(item, dict):
            continue
        link = _endpoint(str(item.get("url") or "").strip())
        if not link:
            continue
        title = str(item.get("title") or "").strip()
        out.append({"title": title or link, "url": link, "snippet": str(item.get("content") or "").strip()})
        if len(out) >= count:
            break
    return out


def _duckduckgo(query, count):
    text, _ = _http_get(f"{DDG_HTML}?q={quote(query)}")
    if not text:
        return []
    parser = _DDGParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 — malformed markup must never crash a turn
        return []
    out = []
    for row in parser.results:
        link = _endpoint(row["url"])
        if not link:
            continue
        out.append({"title": row["title"] or link, "url": link, "snippet": row["snippet"]})
        if len(out) >= count:
            break
    return out


def search(query, *, count=SEARCH_RESULTS):
    """Search the web and return up to ``count`` dicts with title/url/snippet.

    A direct, browser-impersonated DuckDuckGo HTML query first (reliable and
    relevant); if it yields nothing, fall back to the local SearXNG aggregator.
    """
    query = (query or "").strip()
    if not query:
        return []
    hits = _duckduckgo(query, count)
    if not hits:
        hits = _searxng(query, count)
    return hits


def fetch(url):
    """Fetch a page (browser-impersonated) and return readable text (bounded). Empty on failure."""
    safe = _endpoint(url)
    if not safe:
        return ""
    text, ctype = _http_get(safe)
    if not text:
        return ""
    if ctype and not (ctype.startswith("text/") or "html" in ctype or "xml" in ctype or "json" in ctype):
        return ""
    extractor = _TextExtractor()
    try:
        extractor.feed(text)
        extractor.close()
    except Exception:  # noqa: BLE001 — malformed markup must never crash a turn
        return ""
    return extractor.text()[:PAGE_TEXT_CHARS]


def search_and_fetch(query, *, results=SEARCH_RESULTS, pages=FETCH_PAGES):
    """Search then fetch the top pages; return (context_block, sources)."""
    hits = search(query, count=results)
    sources = []
    sections = []
    for hit in hits[:max(1, pages)]:
        text = fetch(hit["url"])
        if not text:
            continue
        sources.append({"title": hit["title"], "url": hit["url"]})
        sections.append(f"### {hit['title']}\nURL: {hit['url']}\n{text}")
    if not sections:
        # No page text, but we may still have snippets worth showing.
        for hit in hits[:pages]:
            if hit["snippet"]:
                sources.append({"title": hit["title"], "url": hit["url"], "snippet": hit["snippet"]})
        if not sources:
            return "", []
        snippet_block = "\n\n".join(
            f"### {h['title']}\nURL: {h['url']}\n{h.get('snippet', '')}" for h in hits[:pages]
        )
        return snippet_block, sources
    return "\n\n".join(sections), sources

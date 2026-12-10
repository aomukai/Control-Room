"""Local web search + page fetch for the plain card chat.

The Control Room runs its own SearXNG instance on the loopback interface. This
module gives the simple card chat an OpenWebUI-style "search the web" step: query
SearXNG's JSON API, fetch the top result pages, strip them to readable text, and
assemble a compact context block that rides in front of the model turn.

Everything is stdlib so it works on any host; the SearXNG endpoint comes from
``CONTROL_ROOM_SEARXNG_URL`` (default ``http://127.0.0.1:8888``).

Network access is deliberately narrow: only http/https, short timeouts, small
size caps, no redirects to non-http schemes. Search errors degrade to an empty
result list rather than failing the whole chat turn.
"""

import os
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import ProxyHandler, Request, build_opener

DEFAULT_SEARXNG = "http://127.0.0.1:8888"
SEARCH_RESULTS = 5
FETCH_PAGES = 3
FETCH_TIMEOUT = 10
FETCH_MAX_BYTES = 500 * 1024
PAGE_TEXT_CHARS = 4000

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
        joined = " ".join(self._parts)
        return " ".join(joined.split())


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


def search(query, *, count=SEARCH_RESULTS):
    """Query SearXNG and return up to ``count`` dicts with title/url/snippet."""
    query = (query or "").strip()
    if not query:
        return []
    url = f"{_searxng_url()}/search?q={quote(query)}&format=json"
    try:
        response = _OPENER.open(Request(url, headers={"Accept": "application/json"}), timeout=FETCH_TIMEOUT)
        with response:
            import json

            body = json.loads(_bounded_read(response, 2 * 1024 * 1024).decode("utf-8", "replace"))
    except (HTTPError, URLError, OSError, TimeoutError, ValueError, TypeError):
        return []
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list):
        return []
    out = []
    for item in results:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        link = _endpoint(str(item.get("url") or "").strip())
        if not link:
            continue
        snippet = str(item.get("content") or "").strip()
        out.append({"title": title or link, "url": link, "snippet": snippet})
        if len(out) >= count:
            break
    return out


def fetch(url):
    """Fetch a page and return readable text (bounded). Empty string on failure."""
    safe = _endpoint(url)
    if not safe:
        return ""
    try:
        response = _OPENER.open(
            Request(safe, headers={"User-Agent": "ControlRoom/1.0 (+local)", "Accept": "text/html"}),
            timeout=FETCH_TIMEOUT,
        )
        with response:
            ctype = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or "utf-8"
            raw = _bounded_read(response)
    except (HTTPError, URLError, OSError, TimeoutError, ValueError, TypeError):
        return ""
    if ctype and not (ctype.startswith("text/") or "html" in ctype or "xml" in ctype or ctype == "application/json"):
        return ""
    try:
        html = raw.decode(charset, "replace")
    except (LookupError, TypeError):
        html = raw.decode("utf-8", "replace")
    extractor = _TextExtractor()
    try:
        extractor.feed(html)
        extractor.close()
    except Exception:  # noqa: BLE001 — malformed markup must never crash a turn
        return ""
    text = extractor.text()
    return text[:PAGE_TEXT_CHARS]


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
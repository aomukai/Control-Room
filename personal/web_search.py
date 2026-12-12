"""Local web search + page fetch for the plain card chat.

Search tries DuckDuckGo (with optional curl_cffi impersonation), then the
configured internal SearXNG service. Untrusted page URLs use a separate
transport pinned to validated public addresses, including on redirects.

Network access is deliberately narrow: only http/https, short timeouts, small
size caps. Search errors degrade to an empty result list rather than failing the
whole chat turn. The SearXNG endpoint comes from ``CONTROL_ROOM_SEARXNG_URL``
(default ``http://127.0.0.1:8888``).
"""

import http.client
import ipaddress
import socket
import json
import os
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urljoin, urlparse, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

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


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(ProxyHandler({}), _NoRedirect())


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
            response = _cffi.get(url, allow_redirects=False, impersonate=IMPERSONATE, timeout=FETCH_TIMEOUT,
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
        return raw.decode(charset, "replace")[:FETCH_MAX_BYTES], ctype
    except (LookupError, http.client.HTTPException, HTTPError, URLError, OSError, TimeoutError, ValueError, TypeError):
        return None, None


def _searxng(query, count):
    text, _ = _http_get(f"{_searxng_url()}/search?q={quote(query)}&format=json",
                        accept="application/json")
    if not text:
        return None
    try:
        body = json.loads(text)
    except (ValueError, TypeError):
        return None
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list):
        return None
    if not results and body.get("unresponsive_engines"):
        return None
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
    return out if out or not results else None


def _duckduckgo(query, count):
    text, _ = _http_get(f"{DDG_HTML}?q={quote(query)}")
    if not text:
        return None
    parser = _DDGParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 — malformed markup must never crash a turn
        return None
    out = []
    for row in parser.results:
        link = _endpoint(row["url"])
        if not link:
            continue
        out.append({"title": row["title"] or link, "url": link, "snippet": row["snippet"]})
        if len(out) >= count:
            break
    if not out and "no-results" not in text.lower() and "no results found" not in text.lower():
        return None  # Challenges and unexpected markup aren't valid zero-result pages.
    return out


def search_with_status(query, count=6):
    """A valid zero-result response from either provider suffices for empty."""
    query = (query or "").strip()
    if not query or count <= 0:
        return [], "empty"
    status = "failed"
    for provider in (_duckduckgo, _searxng):
        try:
            hits = provider(query, count)
        except Exception:  # Keep fallback available even on unexpected provider errors.
            continue
        if hits:
            return hits, "ok"
        if hits is not None:
            status = "empty"
    return [], status


def search(query, *, count=SEARCH_RESULTS):
    return search_with_status(query, count)[0]


def _public_address(host, port):
    name = host.rstrip(".")
    if name == "localhost" or name.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
        raise ValueError("local hostname")
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("no addresses")
    for *_, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        if isinstance(ip, ipaddress.IPv6Address):
            ip = ip.ipv4_mapped or ip
        if not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False):
            raise ValueError("non-public address")
    return str(addresses[0][4][0])


def _page_get(url):
    for _ in range(6):
        parsed = urlsplit(url)
        host = parsed.hostname
        if (parsed.scheme not in {"http", "https"} or not host or parsed.username is not None
                or "%" in host or "\\" in parsed.netloc or parsed.port == 0):
            raise ValueError("invalid page URL")
        secure = parsed.scheme == "https"
        port = parsed.port or (443 if secure else 80)
        address = _public_address(host, port)
        cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        conn = cls(host, port, timeout=FETCH_TIMEOUT)
        # Keep the original Host and TLS name but never resolve the host again.
        def connect(*args, endpoint=(address, port)):
            return socket.create_connection(endpoint, FETCH_TIMEOUT)

        conn._create_connection = connect  # type: ignore[attr-defined]
        try:
            target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=~")
            if parsed.query:
                target += "?" + quote(parsed.query, safe="/%:@!$&'()*+,;=?~")
            conn.request("GET", target, headers={"User-Agent": "Mozilla/5.0 (compatible; ControlRoom/1.0)"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if not 200 <= response.status < 300:
                    return None, None, False
                charset = response.headers.get_content_charset() or "utf-8"
                raw = _bounded_read(response, FETCH_MAX_BYTES + 1)
                return (raw[:FETCH_MAX_BYTES].decode(charset, "replace"), response.headers.get_content_type(),
                        len(raw) > FETCH_MAX_BYTES)
        finally:
            conn.close()
    return None, None, False


def fetch_details(url):
    """Distinguish unsuccessful requests from pages without readable text."""
    try:
        text, ctype, clipped = _page_get(url)
        if text is None:
            return "", "failed", False
        if ctype and not (ctype.startswith("text/") or any(t in ctype for t in ("html", "xml", "json"))):
            return "", "empty", clipped
        extractor = _TextExtractor()
        extractor.feed(text)
        extractor.close()
        result = extractor.text()
        return result[:PAGE_TEXT_CHARS], "ok" if result else "empty", clipped or len(result) > PAGE_TEXT_CHARS
    except Exception:  # Bad URLs, transport errors and malformed pages must not break chat.
        return "", "failed", False


def fetch_with_status(url):
    return fetch_details(url)[:2]


def fetch(url):
    return fetch_with_status(url)[0]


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

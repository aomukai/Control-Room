"""Client for Mercury's loopback settings API.

The personal dashboard does not own core or provider configuration: Mercury
does. This module is the small, stdlib-only client the personal host uses to
read Mercury's core directory, record a selection, and deliver health-check
notifications through Mercury's own tool proxy. It is deliberately not a
general-purpose proxy — only the routes below exist. The settings routes present
the personal host's own browser session cookie, which is what Mercury
authenticates the dashboard with; ``notify`` instead carries a shared-secret
header and nothing else, so no browser session travels on the delivery path.

It returns the proxy's status code and parsed body rather than raising on an
HTTP error, so the caller can pass a Mercury refusal through unchanged. A
connection failure still raises (``OSError``/``HTTPException``).
"""

from http.client import HTTPConnection, HTTPSConnection
import json
import os
from urllib.parse import urlsplit

DEFAULT_PROXY = "http://127.0.0.1:8878"
# A few seconds: the proxy is loopback, so a slow response is a failure, not a
# request worth holding the browser's request open for.
TIMEOUT = 5.0
NOTIFY_TIMEOUT = 15.0


def base_url():
    """The Mercury tool-proxy base URL, from the environment or the default."""
    return os.environ.get("CONTROL_ROOM_MERCURY_PROXY") or DEFAULT_PROXY


def _connection(url):
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    if parts.scheme == "https":
        return HTTPSConnection(host, parts.port or 443, timeout=TIMEOUT)
    return HTTPConnection(host, parts.port or 80, timeout=TIMEOUT)


def _request(url, method, path, cookie, host, payload=None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    # The caller passes the personal host's own loopback name and its own
    # session cookie. It cannot be recovered from the browser's ``Cookie``
    # header: the loopback cookie jar is shared by every Control Room port, so
    # a browser paired with more than one host sends several
    # ``control_room_session_<port>`` cookies and the first one is not
    # necessarily this host's. Naming the host directly is what Mercury's
    # pairing-HMAC check requires.
    headers = {"Cookie": cookie, "Host": host}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    connection = _connection(url)
    if path == "/settings/bridges":
        connection.timeout = 60
    try:
        connection.request(method, path, body, headers)
        with connection.getresponse() as response:
            raw = response.read()
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError):
                parsed = {}
            return response.status, parsed if isinstance(parsed, dict) else {}
    finally:
        connection.close()


def cores(base_url, cookie, host):
    """``GET /settings/cores``: Mercury's core directory summary."""
    return _request(base_url, "GET", "/settings/cores", cookie, host)


def select(base_url, cookie, host, scope, core_id):
    """``POST /settings/select``: bind one scope to a Mercury core."""
    return _request(base_url, "POST", "/settings/select", cookie, host,
                    {"scope": scope, "coreId": core_id})


def notify(url, key, event):
    """``POST /notifications``: deliver one health-check event to Mercury.

    Authentication is a shared secret header — the browser session and its
    loopback cookie travel nowhere on this path, so an unrelated Control Room
    port or a stale browser cannot deliver through it. The timeout is longer
    than dashboard reads: delivery waits on the gateway's own send, not on a
    browser round trip. Same non-raising contract as ``_request``: HTTP errors
    come back as ``(status, payload)``, connection failures raise.
    """
    body = json.dumps(event).encode("utf-8")
    connection = _connection(url)
    connection.timeout = NOTIFY_TIMEOUT
    headers = {"X-Control-Room-Notify-Key": key,
               "Content-Type": "application/json",
               "Content-Length": str(len(body))}
    try:
        connection.request("POST", "/notifications", body, headers)
        with connection.getresponse() as response:
            raw = response.read()
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError):
                parsed = {}
            return response.status, parsed if isinstance(parsed, dict) else {}
    finally:
        connection.close()

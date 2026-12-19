"""Client for Mercury's loopback settings API.

The personal dashboard does not own core or provider configuration: Mercury
does. This module is the small, stdlib-only client the dashboard's bridge uses
to read Mercury's core directory and record a selection through Mercury's own
tool proxy. It is deliberately not a general-purpose proxy — only the two routes
below exist — and it forwards the browser's session cookie, which is what
Mercury authenticates the dashboard with.

It returns the proxy's status code and parsed body rather than raising on an
HTTP error, so the bridge can pass a Mercury refusal through unchanged. A
connection failure still raises (``OSError``/``HTTPException``), which the
bridge turns into a 502.
"""

from http.client import HTTPConnection, HTTPSConnection
import json
import os
from urllib.parse import urlsplit

DEFAULT_PROXY = "http://127.0.0.1:8878"
# A few seconds: the proxy is loopback, so a slow response is a failure, not a
# request worth holding the browser's request open for.
TIMEOUT = 5.0


def base_url():
    """The Mercury tool-proxy base URL, from the environment or the default."""
    return os.environ.get("CONTROL_ROOM_MERCURY_PROXY") or DEFAULT_PROXY


def _connection(url):
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    if parts.scheme == "https":
        return HTTPSConnection(host, parts.port or 443, timeout=TIMEOUT)
    return HTTPConnection(host, parts.port or 80, timeout=TIMEOUT)


def _host_header(cookie):
    """The ``Host`` Mercury requires: the personal host's loopback name.

    Mercury proves the operator session with the pairing HMAC for the personal
    host's own ``127.0.0.1:<port>`` and refuses any other ``Host``. This client
    knows only the proxy's address, but the cookie's name carries the port —
    ``control_room_session_<port>`` — so the personal host is recoverable from
    the very credential Mercury checks."""
    for part in str(cookie or "").split(";"):
        name = part.strip().partition("=")[0]
        if name.startswith("control_room_session_"):
            port = name[len("control_room_session_"):]
            if port.isdigit() and 1 <= int(port) <= 65535:
                return "127.0.0.1" if int(port) == 80 else f"127.0.0.1:{int(port)}"
    return None


def _request(url, method, path, cookie, payload=None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Cookie": cookie}
    host = _host_header(cookie)
    if host is not None:
        headers["Host"] = host
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    connection = _connection(url)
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


def cores(base_url, cookie):
    """``GET /settings/cores``: Mercury's core directory summary."""
    return _request(base_url, "GET", "/settings/cores", cookie)


def select(base_url, cookie, scope, core_id):
    """``POST /settings/select``: bind one scope to a Mercury core."""
    return _request(base_url, "POST", "/settings/select", cookie, {"scope": scope, "coreId": core_id})

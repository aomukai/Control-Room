"""Host-issued conversation and turn identity for the Mercury tool-proxy transport.

A conversation-profile turn reaches its card endpoint through this loopback
bridge instead of directly. The sandboxed agent holds only a per-turn
capability, never the endpoint bearer; the bridge proves the capability,
stamps the host-owned identity of the admitted mycelium, conversation and turn,
signs it with the endpoint bearer the tool proxy already authenticates the
installation with, drops every inbound identity header and the capability, and
relays the request and the response unchanged.

The identity is derived here, from the host's own session state, never from
model-visible prompt text, and is presented to the endpoint as untrusted until
its signature verifies. The signing shape mirrors ``pairing.Pairing.sign``
(colon-separated purpose-prefixed data, ``hmac.digest`` SHA-256 hex).
"""

import hashlib
import hmac
import json
import re
import secrets
import socket
import threading
import time
from http.client import HTTPException, HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

IDENTITY_VERSION = "3"
# The env-var name the generated per-turn models.yml references as the provider
# ``apiKey``. Its value is the per-turn capability, not the endpoint bearer.
CAPABILITY_ENV = "CONTROL_ROOM_TURN_CAPABILITY"
MYCELIUM_HEADER = "X-Control-Room-Mycelium"
CONVERSATION_HEADER = "X-Control-Room-Conversation"
TURN_HEADER = "X-Control-Room-Turn"
ISSUED_HEADER = "X-Control-Room-Issued"
# The registry route a turn carries to a local intermediary: the trusted core
# registry the card was resolved from and the registry's own endpoint id. Both
# are empty for a personal card. The values are ids, never credentials.
REGISTRY_HEADER = "X-Control-Room-Core-Registry"
ENDPOINT_HEADER = "X-Control-Room-Core-Endpoint"
# The sha256 hex of the trusted upstream base URL the route resolves to, so the
# intermediary posts a turn only to the destination the host signed at binding.
# Empty for a personal card. A hash, never the URL and never a credential.
DESTINATION_HEADER = "X-Control-Room-Core-Destination"
SIGNATURE_HEADER = "X-Control-Room-Signature"
IDENTITY_HEADERS = (MYCELIUM_HEADER, CONVERSATION_HEADER, TURN_HEADER, ISSUED_HEADER,
                    REGISTRY_HEADER, ENDPOINT_HEADER, DESTINATION_HEADER)
IDENTITY_PREFIX = "x-control-room-"
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
ROUTE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DESTINATION = re.compile(r"[a-f0-9]{64}")
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})

MAX_BODY = 64 * 1024 * 1024
MAX_RESPONSE = 256 * 1024 * 1024
MAX_CHUNK = 64 * 1024
MAX_REQUESTS = 1024
MAX_CONNECTIONS = 4
TIMEOUT = 300
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "content-length",
})


def identity_payload(mycelium, conversation, turn, issued, registry="", endpoint="",
                     destination="", version=IDENTITY_VERSION):
    """The versioned canonical string an identity signature covers.

    Version 3 covers the registry route and the destination fingerprint as well,
    so neither the endpoint id a turn is routed by nor the trusted upstream it
    resolves to can be changed without invalidating the host's signature.
    """
    return (f"control-room-identity:{version}:{mycelium}:{conversation}:{turn}:{issued}:"
            f"{registry}:{endpoint}:{destination}")


def destination_fingerprint(url):
    """The sha256 hex of a trusted upstream base URL, as both ends compute it.

    The hash is over the URL with a single trailing slash removed, so an
    intermediary resolves the same route URL and settles the same fingerprint.
    Identical to Mercury's ``mercury.core_routes.fingerprint``.
    """
    return hashlib.sha256(url.rstrip("/").encode("utf-8")).hexdigest()


def loopback(base_url):
    """Whether an endpoint URL is on this machine, i.e. an intermediary."""
    host = urlsplit(base_url).hostname if isinstance(base_url, str) else None
    return host in LOOPBACK


def card_route(card):
    """The trusted registry route a resolved card carries, or None.

    ``(registry, registry endpoint id)`` — ids only, never credentials. A card
    without both is a personal card or an unprojected card and carries none.
    """
    registry = (card or {}).get("registry")
    endpoint = (card or {}).get("registryEndpoint")
    if (isinstance(registry, str) and ROUTE.fullmatch(registry)
            and isinstance(endpoint, str) and ROUTE.fullmatch(endpoint)):
        return registry, endpoint
    return None


def card_destination(card):
    """The trusted upstream fingerprint a projected registry card carries, or None.

    ``registryDestination`` is the sha256 hex Control Room computed from the
    registry's own provider store when the card was resolved for a turn. It is
    a hash, never a URL or a credential.
    """
    value = (card or {}).get("registryDestination")
    if isinstance(value, str) and DESTINATION.fullmatch(value):
        return value
    return None


def turn_route(base_url, card):
    """The route one turn must carry to *base_url*, or None for a personal card.

    Only a loopback intermediary — the local tool proxy — has to be told the
    turn's real upstream. A card resolved from a trusted registry MUST be routed
    through such an intermediary: executed directly against a remote endpoint it
    would carry no identity the endpoint could verify, so the turn fails closed
    here instead of running unproxied and unauthenticated.
    """
    route = card_route(card)
    if route is None:
        return None
    if not loopback(base_url):
        raise ValueError(
            "This core is a trusted registry's card, but its endpoint is not a local tool proxy "
            "to route the turn through; it cannot be run without a verifiable identity.")
    return route


def signed_identity_headers(key, *, mycelium, conversation, turn, route=None, destination="",
                            issued=None):
    """The signed version 3 identity headers for one turn.

    Shared by the sandbox bridge and the host's own chat path so both present the
    same claim for a turn. ``route`` is ``(registry, endpoint)`` or None, and
    ``destination`` is the trusted upstream fingerprint that route resolves to:
    both are present together for a routed turn and empty together for a personal
    card, so a routed turn can never be signed without its destination.
    """
    for name, value in (("mycelium", mycelium), ("conversation", conversation),
                        ("turn", turn)):
        if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
            raise ValueError(f"The {name} identity is invalid.")
    registry, endpoint = ("", "") if route is None else route
    if route is None:
        if destination:
            raise ValueError("A personal card cannot carry a core destination.")
        destination = ""
    else:
        for name, value in (("registry", registry), ("endpoint", endpoint)):
            if not isinstance(value, str) or not ROUTE.fullmatch(value):
                raise ValueError(f"The core route {name} is invalid.")
        if not isinstance(destination, str) or DESTINATION.fullmatch(destination) is None:
            raise ValueError("The core destination fingerprint is invalid.")
    if (not isinstance(key, str) or not key or not key.isascii()
            or any(character < " " for character in key)):
        raise ValueError("The endpoint credentials cannot sign an identity.")
    issued = str(int(time.time())) if issued is None else issued
    signature = identity_signature(
        key, identity_payload(mycelium, conversation, turn, issued, registry, endpoint,
                              destination))
    return {MYCELIUM_HEADER: mycelium, CONVERSATION_HEADER: conversation, TURN_HEADER: turn,
            ISSUED_HEADER: issued, REGISTRY_HEADER: registry, ENDPOINT_HEADER: endpoint,
            DESTINATION_HEADER: destination, SIGNATURE_HEADER: signature}


def identity_signature(key, payload):
    """HMAC-SHA256 of the canonical identity, keyed by the endpoint bearer."""
    return hmac.digest(key.encode("ascii"), payload.encode("ascii"), "sha256").hex()


def _stop_socket(sock):
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _Server(ThreadingHTTPServer):
    request_queue_size = MAX_CONNECTIONS
    daemon_threads = True

    def __init__(self, bridge):
        self.bridge = bridge
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(("127.0.0.1", 0), _Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        if not self.bridge._track(request):
            self.slots.release()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.bridge._untrack(request)
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.bridge._untrack(request)
            self.slots.release()

    def handle_error(self, request, client_address):
        pass  # Request lines, headers and upstream exceptions can contain secrets.


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(TIMEOUT)
        super().setup()

    def log_message(self, *args):
        pass  # Never log the capability, identity headers or request bodies.

    def do_POST(self):
        bridge = self.server.bridge
        headers = self.headers
        expected_host = f"127.0.0.1:{self.server.server_port}"
        authorization = headers.get_all("Authorization", [])
        if (headers.get_all("Origin") or headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
                or headers.get_all("Host", []) != [expected_host]):
            self._error(403, "Local model transport access denied.")
            return
        if len(authorization) != 1 or not hmac.compare_digest(
                authorization[0].encode("latin1"), bridge._header):
            self._error(401, "Local model transport credentials are missing or invalid.")
            return
        if not self.path.startswith(bridge._prefix):
            self._error(404, "Unknown local model transport route.")
            return
        sizes = headers.get_all("Content-Length", [])
        if (len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,8}", sizes[0])
                or headers.get_all("Transfer-Encoding") or headers.get_all("Content-Encoding")):
            self._error(400, "Expected one request body with a content length.")
            return
        length = int(sizes[0])
        if length > MAX_BODY:
            self._error(413, "The request is too large for the local model transport.")
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body.")
        except (OSError, ValueError):
            self._error(400, "Expected one request body with a content length.")
            return
        if not bridge._claim():
            self._error(429, "This turn reached the local model transport request limit.")
            return
        self._forward(bridge, body)

    def _forward(self, bridge, body):
        headers = {
            name: value for name, value in self.headers.items()
            if name.lower() not in HOP_BY_HOP and name.lower() != "host"
            and name.lower() != "authorization" and not name.lower().startswith(IDENTITY_PREFIX)
            and not name.lower().startswith("x-forwarded-") and name.lower() != "forwarded"
        }
        headers["Authorization"] = "Bearer " + bridge._token
        headers["Content-Length"] = str(len(body))
        for header, value in bridge.identity_headers().items():
            headers[header] = value
        connection = bridge._connection()
        network = None
        stream_started = False
        try:
            connection.connect()
            network = connection.sock
            if not bridge._track(network):
                return
            connection.request("POST", self.path, body, headers)
            with connection.getresponse() as response:
                self.send_response(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in HOP_BY_HOP and name.lower() != "connection":
                        self.send_header(name, value)
                self.send_header("Connection", "close")
                self.end_headers()
                stream_started = True
                if response.status not in (204, 304):
                    self._relay(response)
        except (OSError, HTTPException, ValueError):
            if not stream_started and not bridge._stopped.is_set():
                self._error(502, "Could not reach the tool-proxy endpoint.")
        finally:
            bridge._untrack(network)
            connection.close()

    def _relay(self, response):
        total = 0
        while True:
            chunk = response.read(MAX_CHUNK)
            if not chunk:
                return
            total += len(chunk)
            if total > MAX_RESPONSE:
                return
            # No intermediate buffering. A slow consumer applies backpressure.
            self.wfile.write(chunk)

    def _error(self, status, message):
        body = json.dumps({"error": {"message": message}}).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._error(405, "This local model transport accepts only model POST requests.")


class ConversationIdentityBridge:
    """Give one conversation turn its own endpoint route, without the bearer.

    ``endpoint`` is the card's saved base URL (origin and optional base path);
    ``key`` is the endpoint bearer that stays host-side. The sandbox sees only
    ``capability``, which is proven here and stripped before forwarding.
    """

    def __init__(self, endpoint, key, *, mycelium, conversation, turn, route=None,
                 destination=""):
        upstream = urlsplit(endpoint) if isinstance(endpoint, str) else None
        if (upstream is None or upstream.scheme not in ("http", "https") or not upstream.hostname
                or upstream.username is not None or upstream.password is not None
                or upstream.query or upstream.fragment):
            raise ValueError("The card endpoint cannot carry a host-issued identity.")
        if (not isinstance(key, str) or not key or not key.isascii()
                or any(ord(char) <= 32 or ord(char) == 127 for char in key)):
            raise ValueError("The card endpoint credentials cannot sign an identity.")
        for name, value in (("mycelium", mycelium), ("conversation", conversation), ("turn", turn)):
            if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
                raise ValueError(f"The {name} identity is invalid.")
        self._upstream = upstream
        self._token = key
        self.mycelium, self.conversation, self.turn = mycelium, conversation, turn
        self.route = tuple(route) if route else None
        self.destination = destination if self.route else ""
        self._identity = signed_identity_headers(
            key, mycelium=mycelium, conversation=conversation, turn=turn, route=self.route,
            destination=self.destination)
        self.issued = self._identity[ISSUED_HEADER]
        self.signature = self._identity[SIGNATURE_HEADER]
        self._prefix = upstream.path if upstream.path.startswith("/") else ""
        self.capability = secrets.token_urlsafe(32)
        self._header = ("Bearer " + self.capability).encode("ascii")
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._sockets = set()
        self._remaining = MAX_REQUESTS
        self._directory = TemporaryDirectory(prefix="control-room-identity-")
        self._server = _Server(self)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}{self._prefix}"
        self._worker = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.1}, daemon=True,
                                        name="control-room-identity")
        self._worker.start()

    def identity_headers(self):
        return dict(self._identity)

    def profile_file(self, document):
        """Write a per-turn models.yml copy and return its path."""
        path = Path(self._directory.name) / "models.yml"
        path.write_text(json.dumps(document, sort_keys=True))
        return path

    def _connection(self):
        # Verifies certificates with the system trust store. It consults no
        # proxy settings, follows no redirect, and accepts no caller URL.
        host, port = self._upstream.hostname, self._upstream.port
        if self._upstream.scheme == "https":
            return HTTPSConnection(host, port or 443, timeout=TIMEOUT)
        return HTTPConnection(host, port or 80, timeout=TIMEOUT)

    def _track(self, sock):
        with self._lock:
            if self._stopped.is_set():
                return False
            self._sockets.add(sock)
            return True

    def _untrack(self, sock):
        with self._lock:
            self._sockets.discard(sock)

    def _claim(self):
        with self._lock:
            if self._stopped.is_set() or not self._remaining:
                return False
            self._remaining -= 1
            return True

    def close(self):
        with self._lock:
            if self._stopped.is_set():
                return
            self._stopped.set()
            for sock in self._sockets:
                _stop_socket(sock)
        self._server.shutdown()
        self._server.server_close()
        self._worker.join(timeout=1)
        self._directory.cleanup()

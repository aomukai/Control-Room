"""A scoped localhost Responses bridge for an isolated Codex turn."""

import hmac
from http.client import HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import socket
import threading

from chatgpt_auth import _json

UPSTREAM_HOST = "api.openai.com"
ROUTE = "/v1/responses"
MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{0,95}")
SAFE_REQUEST_ID = re.compile(r"req_[a-zA-Z0-9_-]{1,120}")
# The Codex client names the conversation it continues on every request, and the
# provider routes its prompt cache by that identity. The bridge must carry these
# upstream: replaying them as an anonymous client is what leaves a continuation
# with only the static prompt prefix cached.
AFFINITY_HEADERS = (
    "session-id", "thread-id", "x-client-request-id", "x-codex-window-id",
    "x-codex-turn-metadata", "x-codex-beta-features", "originator",
)
HEADER_VALUE = re.compile(r"[\x21-\x7e][\x20-\x7e]{0,2047}")
MAX_BODY = 8 * 1024 * 1024
MAX_LINE = 2 * 1024 * 1024
MAX_STREAM = 32 * 1024 * 1024
MAX_REQUESTS = 64
MAX_CONNECTIONS = 4
TIMEOUT = 25


def _connection():
    # HTTPSConnection verifies certificates with the system trust store. It does
    # not consult proxy settings, follow redirects, or accept a caller URL.
    return HTTPSConnection(UPSTREAM_HOST, timeout=TIMEOUT)


def _stop_socket(sock):
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class _Server(ThreadingHTTPServer):
    request_queue_size = MAX_CONNECTIONS
    daemon_threads = True

    def __init__(self, proxy):
        self.proxy = proxy
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(("127.0.0.1", 0), _Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        if not self.proxy._track(request):
            self.slots.release()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.proxy._untrack(request)
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.proxy._untrack(request)
            self.slots.release()

    def handle_error(self, request, client_address):
        pass  # Request lines, headers and upstream exceptions can contain secrets.


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(TIMEOUT)
        super().setup()

    def log_message(self, *args):
        pass  # Never log capability headers, request bodies, or tool context.

    def _affinity(self):
        """The conversation identity the client sent, or ``None`` when malformed.

        Only the allow-listed names leave this process, each as a single bounded
        printable value, so a client cannot smuggle a header or a newline
        upstream through the bridge."""
        carried = {}
        for name in AFFINITY_HEADERS:
            values = self.headers.get_all(name, [])
            if not values:
                continue
            if len(values) != 1 or not HEADER_VALUE.fullmatch(values[0]):
                return None
            carried[name] = values[0]
        return carried

    def do_POST(self):
        proxy = self.server.proxy
        headers = self.headers
        expected_host = f"127.0.0.1:{self.server.server_port}"
        authorization = headers.get_all("Authorization", [])
        if (
            headers.get_all("Host", []) != [expected_host]
            or headers.get_all("Origin")
            or headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
            or len(authorization) != 1
            or not hmac.compare_digest(authorization[0].encode("latin1"), proxy._header)
        ):
            self._error(403, "Local model transport access denied.")
            return
        if self.path != ROUTE:
            self._error(404, "Unknown local model transport route.")
            return
        affinity = self._affinity()
        if affinity is None:
            self._error(400, "Expected one well-formed copy of each conversation header.")
            return
        sizes = headers.get_all("Content-Length", [])
        if (
            len(sizes) != 1 or not re.fullmatch(r"[1-9][0-9]{0,7}", sizes[0])
            or headers.get_all("Transfer-Encoding") or headers.get_all("Content-Encoding")
            or len(headers.get_all("Content-Type", [])) != 1
            or headers.get_content_type() != "application/json"
        ):
            self._error(400, "Expected one JSON request body with a content length.")
            return
        length = int(sizes[0])
        if length > MAX_BODY:
            self._error(413, "The Codex request is too large for the local model transport.")
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete request body.")
            payload = _json(raw)
            if (
                payload.get("model") != proxy.model or payload.get("store") is not False
                or payload.get("stream") is not True or not isinstance(payload.get("input"), list)
            ):
                raise ValueError("Invalid selected model or streaming settings.")
            if proxy.effort is not None:
                reasoning = payload.setdefault("reasoning", {})
                if not isinstance(reasoning, dict):
                    raise ValueError("Invalid reasoning configuration.")
                reasoning["effort"] = proxy.effort
            body = json.dumps(payload, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")).encode("ascii")
            if len(body) > MAX_BODY:
                self._error(413, "The Codex request is too large for the local model transport.")
                return
        except (ValueError, RecursionError):
            self._error(400, "Expected the selected model, input, and streaming without storage.")
            return
        if not proxy._claim():
            self._error(429, "This Codex turn reached the local model transport request limit.")
            return
        self._forward(proxy, body, affinity)

    def _forward(self, proxy, body, affinity):
        connection = _connection()
        network = None
        stream_started = False
        headers = {
            "Authorization": "Bearer " + proxy._token,
            "Content-Type": "application/json", "Accept": "text/event-stream",
            "User-Agent": "Control-Room/1.0", "originator": "Control Room",
        }
        # The client's own conversation identity outranks the anonymous default
        # above, so a continuation reaches the provider as the same conversation.
        headers.update(affinity)
        try:
            connection.connect()
            network = connection.sock
            if not proxy._track(network):
                return
            connection.request("POST", ROUTE, body, headers)
            if proxy.effort is not None:
                proxy.observed["transmittedEffort"] = proxy.effort
            with connection.getresponse() as response:
                if response.status != 200:
                    self._remote_error(proxy, response)
                    return
                # The plan endpoint streams SSE but sometimes omits the
                # Content-Type, so only treat an explicit JSON body as an error.
                if response.headers.get_content_type() == "application/json":
                    self._error(502, "The ChatGPT plan endpoint returned an unreadable stream.")
                    return
                self._headers(200, "text/event-stream")
                stream_started = True
                self._stream(proxy, response)
        except (OSError, HTTPException, ValueError, RecursionError):
            if not stream_started and not proxy._stopped.is_set():
                self._error(502, "Could not reach the ChatGPT plan endpoint.")
        finally:
            proxy._untrack(network)
            connection.close()

    def _stream(self, proxy, response):
        total = 0
        secret = proxy._token.encode("ascii")
        while not proxy._stopped.is_set():
            line = response.readline(MAX_LINE + 1)
            total += len(line)
            if not line or len(line) > MAX_LINE or total > MAX_STREAM:
                return
            # No intermediate buffering. A slow consumer applies backpressure.
            # The token is absent from the forwarded request body and logs.
            if line.startswith(b"data:") and b"response.completed" in line:
                try:
                    event = _json(line[5:].strip())
                    if event.get("type") == "response.completed":
                        value = event["response"]["reasoning"]["effort"]
                        if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value):
                            proxy.observed["acknowledgedEffort"] = value
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    pass
            self.wfile.write(line.replace(secret, b"[redacted]"))
            if line.startswith(b"data:") and b"response.failed" in line:
                try:
                    error = _json(line[5:].strip())["response"]["error"]
                    proxy._record_error(error.get("code"))
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    pass

    def _remote_error(self, proxy, response):
        code = None
        try:
            body = _json(response.read(32_000))
            error = body.get("error")
            if isinstance(error, dict):
                code = proxy._record_error(error.get("code"))
        except (OSError, HTTPException, ValueError, RecursionError):
            pass
        status = response.status if 400 <= response.status <= 599 else 502
        identifier = response.getheader("x-request-id")
        request_id = identifier if identifier and SAFE_REQUEST_ID.fullmatch(identifier) else None
        # Send only a safe message and structured code. Upstream diagnostics may
        # include submitted context and must not be copied to transcripts.
        self._error(status, f"The ChatGPT plan endpoint rejected the request (HTTP {status}).",
                    code=code, request_id=request_id)

    def _headers(self, status, content_type, *, length=None, request_id=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        if request_id:
            self.send_header("x-request-id", request_id)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _error(self, status, message, *, code=None, request_id=None):
        details = {"message": message}
        if code:
            details["code"] = code
        body = json.dumps({"error": details}).encode("ascii")
        self._headers(status, "application/json", length=len(body), request_id=request_id)
        self.wfile.write(body)

    def do_GET(self):
        self._error(405, "This local model transport accepts only Responses POST requests.")


class PlanProxy:
    """Give one native turn bounded Responses access without giving it the token."""

    def __init__(self, access_token, model, *, effort=None, observed=None):
        self.effort = effort
        self.observed = observed if observed is not None else {}
        if (
            not isinstance(model, str) or not MODEL.fullmatch(model)
            or not isinstance(access_token, str) or not access_token or not access_token.isascii()
            or any(ord(char) <= 32 or ord(char) == 127 for char in access_token)
        ):
            raise ValueError("The selected ChatGPT plan credentials are invalid.")
        self.model = model
        self.capability = secrets.token_urlsafe(32)
        self._header = ("Bearer " + self.capability).encode("ascii")
        self._token = access_token
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._sockets = set()
        self._remaining = MAX_REQUESTS
        self.error_code = None
        self._server = _Server(self)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._worker = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1},
                                        daemon=True, name="codex-plan-transport")
        self._worker.start()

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

    def _record_error(self, code):
        if isinstance(code, str) and SAFE_CODE.fullmatch(code) and self._token not in code:
            with self._lock:
                self.error_code = code
            return code
        return None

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

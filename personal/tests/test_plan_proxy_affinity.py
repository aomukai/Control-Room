"""The plan bridge must carry the client's conversation identity upstream.

The provider routes its prompt cache by the identity the Codex client sends
(session-id / thread-id / window id / turn metadata / originator). The bridge
previously replayed every request as an anonymous Control Room client, which is
what left a continuation with only the static prompt prefix cached.

Run with PYTHONPATH=personal python3 -B -m pytest personal/tests -q
"""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from plan_proxy import PlanProxy

SSE = (b'data: {"type":"response.completed","response":{"id":"resp_test","status":"completed",'
       b'"output":[],"reasoning":{"effort":"low"}}}\n\n')

BODY = json.dumps(dict(model="gpt-6.3-astra", input=[dict(type="message", role="user",
                                                          content=[dict(type="input_text", text="hi")])],
                       stream=True, store=False)).encode()

CLIENT_IDENTITY = {
    "session-id": "01a2b3c4-2b33-7a51-9796-2a130f88d821",
    "thread-id": "01a2b3c4-2b33-7a51-9796-2a130f88d821",
    "x-client-request-id": "01a2b3c4-2b33-7a51-9796-2a130f88d821",
    "x-codex-window-id": "01a2b3c4-2b33-7a51-9796-2a130f88d821:0",
    "x-codex-turn-metadata": json.dumps({"session_id": "01a2b3c4-2b33-7a51-9796-2a130f88d821",
                                         "context_window_id": "x", "request_kind": "turn"}),
    "x-codex-beta-features": "remote_compaction_v2",
    "originator": "codex_cli_rs",
}


class Recorder(BaseHTTPRequestHandler):
    """Records the headers of every upstream request on the loopback address."""
    protocol_version = "HTTP/1.1"
    received = None

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).received.append((self.path, self.headers.items()))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(SSE)


class Affinity(TestCase):
    def setUp(self):
        Recorder.received = []
        self.recorder = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        self.addCleanup(self.recorder.server_close)
        Thread(target=self.recorder.serve_forever, daemon=True).start()
        self.addCleanup(self.recorder.shutdown)
        transport = patch("plan_proxy._connection",
                          lambda: HTTPConnection(*self.recorder.server_address, timeout=5))
        transport.start()
        self.addCleanup(transport.stop)
        self.proxy = PlanProxy("synthetic-token", "gpt-6.3-astra")
        self.addCleanup(self.proxy.close)
        self.bridge = ("127.0.0.1", self.proxy._server.server_port)

    def client(self):
        connection = HTTPConnection(*self.bridge, timeout=8)
        self.addCleanup(connection.close)
        return connection

    def call(self, headers):
        # The capability and the client identity travel together, exactly as the
        # Codex app-server sends them to the bridge.
        client = self.client()
        client.putrequest("POST", "/v1/responses")
        for name, value in headers.items():
            client.putheader(name, value)
        client.putheader("Authorization", "Bearer " + self.proxy.capability)
        client.putheader("Content-Length", str(len(BODY)))
        client.putheader("Content-Type", "application/json")
        client.endheaders()
        client.send(BODY)
        response = client.getresponse()
        return response.status, response.read()

    def test_client_identity_reaches_the_provider(self):
        status, body = self.call(dict(CLIENT_IDENTITY))
        self.assertEqual(status, 200)
        self.assertIn(b"response.completed", body)
        self.assertEqual(len(Recorder.received), 1)
        path, headers = Recorder.received[0]
        self.assertEqual(path, "/v1/responses")
        sent = dict(headers)
        for name, value in CLIENT_IDENTITY.items():
            self.assertEqual(sent.get(name), value, name)
        # The substituted credential is the plan token, never the capability.
        self.assertEqual(sent.get("Authorization"), "Bearer synthetic-token")
        self.assertNotIn(self.proxy.capability, json.dumps(list(headers)))

    def test_an_unlisted_client_header_is_not_forwarded(self):
        status, _ = self.call(dict(CLIENT_IDENTITY, **{"x-secret-context": "must-not-leave-this-process"}))
        self.assertEqual(status, 200)
        self.assertNotIn("x-secret-context", dict(Recorder.received[0][1]))

    def test_absent_identity_keeps_the_anonymous_defaults(self):
        status, _ = self.call({})
        self.assertEqual(status, 200)
        self.assertEqual(dict(Recorder.received[0][1]).get("originator"), "Control Room")

    def test_malformed_identity_is_refused_before_any_upstream_request(self):
        connection = self.client()
        connection.putrequest("POST", "/v1/responses")
        connection.putheader("Authorization", "Bearer " + self.proxy.capability)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(BODY)))
        connection.putheader("session-id", "one")
        connection.putheader("session-id", "two")
        connection.endheaders()
        connection.send(BODY)
        response = connection.getresponse()
        self.assertEqual(response.status, 400)
        self.assertEqual(Recorder.received, [])

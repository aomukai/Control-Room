"""Tests for the plain card chat (simple_chat) bound to a core preset.

Run with PYTHONPATH=personal python3 -m pytest personal/tests -q
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from memories import InputError
from openai_provider import OpenAICompatible
from simple_chat import SimpleChat

MODEL = "deepseek/deepseek-v4.1-flash"
SCOPE = "a" * 32
CARD = "b" * 32


class EchoProvider:
    """A minimal OpenAI-compatible Chat Completions server that echoes the turn."""

    def __init__(self, reply="canned reply"):
        outer = self
        self.reply = reply
        self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                outer.requests.append((self.path, self.headers.get("Authorization"), body))
                if self.path != "/v1/chat/completions":
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": outer.reply}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class FakeLibrary:
    def __init__(self, root):
        self.root = root

    def require_personal(self, scope):
        if scope != SCOPE:
            raise KeyError(scope)


class FakePresets:
    def __init__(self, by_id):
        self.by_id = by_id

    def get(self, preset_id):
        return self.by_id[preset_id]


class SimpleChatTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.provider = EchoProvider()
        self.addCleanup(self.provider.close)
        self.provider_id = self.store.configure(
            {"name": "Local", "baseUrl": self.provider.base_url, "apiKey": "sk-test"})["id"]
        self.card = {"id": CARD, "name": "Chatty", "endpoint": self.provider_id,
                     "model": MODEL, "cli": None, "runtimeId": self.provider_id,
                     "provider": "openai-compatible", "effort": None}
        self.service = SimpleChat(self.root, FakeLibrary(self.root),
                                  FakePresets({CARD: self.card}), self.store)

    def test_turn_persists_and_get_resumes(self):
        result = self.service.turn(SCOPE, {"presetId": CARD, "question": "hello"})
        self.assertEqual(result["reply"], "canned reply")
        self.assertEqual([(t["role"], t["text"]) for t in result["turns"]],
                         [("user", "hello"), ("assistant", "canned reply")])
        path, auth, body = self.provider.requests[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(auth, "Bearer sk-test")
        self.assertEqual(body["model"], MODEL)
        self.assertFalse(body["stream"])
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])

        # A second turn includes the first exchange in its context.
        self.service.turn(SCOPE, {"presetId": CARD, "question": "again"})
        body = self.provider.requests[-1][2]
        self.assertEqual([m["role"] for m in body["messages"]], ["user", "assistant", "user"])
        self.assertEqual(body["messages"][0]["content"], "hello")

        resumed = self.service.conversation(SCOPE, CARD)
        self.assertEqual(len(resumed["turns"]), 4)

    def test_clear_empties_the_card(self):
        self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})
        self.service.clear(SCOPE, CARD)
        self.assertEqual(self.service.conversation(SCOPE, CARD)["turns"], [])

    def test_card_without_endpoint_is_rejected(self):
        self.service = SimpleChat(self.root, FakeLibrary(self.root),
                                  FakePresets({CARD: {**self.card, "endpoint": None}}), self.store)
        with self.assertRaises(InputError):
            self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})

    def test_unknown_scope_and_card(self):
        with self.assertRaises(KeyError):
            self.service.conversation("c" * 32, CARD)
        with self.assertRaises(InputError):
            self.service.turn(SCOPE, {"presetId": "d" * 32, "question": "hi"})

    def test_missing_key_surfaces_clear_error(self):
        bare = self.store.configure({"name": "NoKey", "baseUrl": self.provider.base_url})["id"]
        self.service = SimpleChat(self.root, FakeLibrary(self.root),
                                  FakePresets({CARD: {**self.card, "endpoint": bare}}), self.store)
        with self.assertRaises(InputError) as caught:
            self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})
        self.assertIn("API key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
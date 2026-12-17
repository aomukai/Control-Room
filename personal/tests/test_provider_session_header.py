"""OpenCode Go chat requests need a fresh x-opencode-session header."""

import io
import json
import unittest
from unittest.mock import patch

import memory_models


class FakeOpener:
    def __init__(self, payload):
        self.requests = []
        self.payload = payload

    def open(self, request, timeout=None):
        self.requests.append(request)
        return io.BytesIO(self.payload)


class ChatRequestHeaderTest(unittest.TestCase):
    def _request(self, base_url):
        opener = FakeOpener(b'{"ok": true}')
        with patch.object(memory_models, "build_opener", return_value=opener):
            result = memory_models._chat_request(base_url, "sk-test", {"model": "m", "messages": []})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(opener.requests), 1)
        return {key.lower(): value for key, value in opener.requests[0].headers.items()}

    def test_opencode_chat_gets_a_fresh_session_header_per_request(self):
        opener = FakeOpener(b'{"ok": true}')
        with patch.object(memory_models, "build_opener", return_value=opener):
            memory_models._chat_request("https://opencode.ai/inference/go/openai/v1", "k", {"model": "m", "messages": []})
            memory_models._chat_request("https://opencode.ai/inference/openai/v1", "k", {"model": "m", "messages": []})
        self.assertEqual(len(opener.requests), 2)
        headers = [{key.lower(): value for key, value in request.headers.items()} for request in opener.requests]
        for row in headers:
            self.assertIn("x-opencode-session", row)
            self.assertTrue(row["x-opencode-session"])
        self.assertNotEqual(headers[0]["x-opencode-session"], headers[1]["x-opencode-session"])

    def test_other_providers_do_not_receive_the_opencode_header(self):
        headers = self._request("https://api.example.invalid/v1")
        self.assertNotIn("x-opencode-session", headers)


if __name__ == "__main__":
    unittest.main()

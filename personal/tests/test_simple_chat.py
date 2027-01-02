"""Tests for the plain card chat (simple_chat) bound to a core preset.

Run with PYTHONPATH=personal python3 -m pytest personal/tests -q
"""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from memories import InputError, STATE_KINDS
from openai_provider import OpenAICompatible
from conversations import Conversations
from memory_models import CompletionError
from memory_processing import MemoryProcessing
from simple_chat import SimpleChat, SUMMARY_SYSTEM
import os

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

    def state_path(self, scope, kind):
        prefix, suffix = STATE_KINDS[kind]
        return self.root / f"{prefix}{scope}{suffix}"


class FakePresets:
    def __init__(self, by_id):
        self.by_id = by_id

    def get(self, preset_id):
        return self.by_id[preset_id]


class StubSearchServer:
    """A local stand-in for SearXNG plus the pages it links to.

    ``/search?q=...&format=json`` returns one result pointing back at
    ``/page``, which serves a small HTML page the fetcher strips to text.
    """

    PAGE_TEXT = "orphan hyperbolic reactor demonstration"

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/search"):
                    payload = json.dumps({"results": [{
                        "title": "Reactor page", "url": f"http://127.0.0.1:{self.server.server_port}/page",
                        "content": "reactor snippet",
                    }]}).encode()
                    ctype = "application/json"
                elif self.path.startswith("/page"):
                    payload = f"<html><body><p>{outer.PAGE_TEXT}</p></body></html>".encode()
                    ctype = "text/html"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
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
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class SimpleChatTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = OpenAICompatible(self.root)
        self.provider = EchoProvider()
        self.addCleanup(self.provider.close)
        self.provider_id = self.store.configure(
            {"name": "Local", "baseUrl": self.provider.base_url, "apiKey": "sk-test",
             "models": [MODEL], "vision": {MODEL: True}})["id"]
        self.card = {"id": CARD, "name": "Chatty", "endpoint": self.provider_id,
                     "model": MODEL, "cli": None, "runtimeId": self.provider_id,
                     "provider": "openai-compatible", "internet": False, "effort": None}
        self.service = SimpleChat(self.root, FakeLibrary(self.root),
                                  FakePresets({CARD: self.card}), self.store)

    def test_card_max_tokens_is_sent_on_inference_requests(self):
        service = SimpleChat(self.root, FakeLibrary(self.root),
                             FakePresets({CARD: {**self.card, "maxTokens": 1234}}), self.store)
        service.turn(SCOPE, {"presetId": CARD, "question": "hello"})
        self.assertEqual(self.provider.requests[-1][2]["max_tokens"], 1234)
        # Without a configured limit the request omits the field for the server default.
        self.service.turn(SCOPE, {"presetId": CARD, "question": "hello"})
        self.assertNotIn("max_tokens", self.provider.requests[-1][2])

    def test_card_context_window_and_max_tokens_drive_compaction(self):
        service = SimpleChat(self.root, FakeLibrary(self.root),
                             FakePresets({CARD: {**self.card, "contextWindow": 20,
                                                 "maxTokens": 777}}), self.store)
        service.turn(SCOPE, {"presetId": CARD, "question": "question one about alpha"})
        service.turn(SCOPE, {"presetId": CARD, "question": "question two about beta"})
        before = len(self.provider.requests)
        service.turn(SCOPE, {"presetId": CARD, "question": "question three about gamma"})
        new_requests = self.provider.requests[before:]
        self.assertEqual(len(new_requests), 2, "compaction adds one summary completion")
        self.assertTrue(all(body["max_tokens"] == 777 for _, _, body in new_requests))
        summary_calls = [b for _, _, b in new_requests
                         if b["messages"][0]["content"] == SUMMARY_SYSTEM]
        self.assertEqual(len(summary_calls), 1)
        self.assertIn("question one about alpha",
                      summary_calls[0]["messages"][1]["content"])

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
        # A single orientation system message leads every turn.
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertEqual(body["messages"][-1]["content"], "hello")

        # A second turn includes the first exchange in its context.
        self.service.turn(SCOPE, {"presetId": CARD, "question": "again"})
        body = self.provider.requests[-1][2]
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(body["messages"][1]["content"], "hello")

        resumed = self.service.conversation(SCOPE, CARD)
        self.assertEqual(len(resumed["turns"]), 4)

    def test_workbench_history_isolates_threads_and_keeps_legacy(self):
        svc = self.service
        svc.turn(SCOPE, {"presetId": CARD, "question": "legacy question"})
        first = svc.turn(SCOPE, {"presetId": CARD, "conversationId": None, "question": "thread one"})
        second = svc.turn(SCOPE, {"presetId": CARD, "conversationId": None, "question": "thread two"})
        ids = [second["conversationId"], first["conversationId"], CARD]
        self.assertEqual([t["id"] for t in svc.history(SCOPE, CARD)["conversations"]], ids)
        self.assertEqual([t["text"] for t in svc.history(SCOPE, CARD, CARD)["turns"]],
                         ["legacy question", "canned reply"])
        svc.turn(SCOPE, {"presetId": CARD, "conversationId": ids[1], "question": "resume one"})
        messages = self.provider.requests[-1][2]["messages"]
        self.assertEqual([m["content"] for m in messages if m["role"] == "user"], ["thread one", "resume one"])
        self.assertEqual(svc.history(SCOPE, CARD, ids[0])["turns"], second["turns"])
        other = "d" * 32
        svc.presets = FakePresets({CARD: self.card, other: {**self.card, "id": other}})
        with self.assertRaises(InputError):
            svc.history(SCOPE, other, ids[1])
        with self.assertRaises(InputError):
            svc.turn(SCOPE, {"presetId": other, "conversationId": ids[1], "question": "reject this"})

    def test_recovered_history_stays_read_only_and_separate(self):
        class Remembered:
            def read(self, scope, chat):
                return {"turns": [{"state": "complete", "question": "remembered question",
                                   "answer": "remembered answer", "created": "2026-01-01T00:00:00Z"}]}
        svc = self.service
        svc.conversations = Remembered()
        recovered = svc.history(SCOPE, CARD)
        self.assertEqual(recovered["conversationId"], "recovered")
        self.assertEqual([t["text"] for t in recovered["turns"]], ["remembered question", "remembered answer"])
        with self.assertRaises(InputError):
            svc.turn(SCOPE, {"presetId": CARD, "conversationId": "recovered", "question": "no mutation"})
        fresh = svc.turn(SCOPE, {"presetId": CARD, "conversationId": None, "question": "fresh", "remember": False})
        self.assertNotEqual(fresh["conversationId"], "recovered")
        self.assertEqual(svc.history(SCOPE, CARD, "recovered")["turns"], recovered["turns"])

    def test_chatgpt_subscription_uses_plan_and_pins_thread(self):
        class Plan:
            account = "account-one"
            def credentials_for_model(self, model):
                return "fake-plan-token", self.account
            def ask(self, model, question, memories, **options):
                self.call = model, question, options
                return "plan reply", [], None

        self.card.update(endpoint=None, cli="codex", provider="chatgpt-plan", internet=False)
        self.service.plan = plan = Plan()
        self.service.library.identity = lambda scope: None
        result = self.service.turn(SCOPE, {"presetId": CARD, "conversationId": None, "question": "hello plan"})
        self.assertEqual(result["reply"], "plan reply")
        self.assertEqual(plan.call[:2], (MODEL, "hello plan"))
        self.assertNotIn("recall", plan.call[2])
        self.assertNotIn("web_call", plan.call[2])
        self.assertEqual(self.provider.requests, [])
        thread = result["conversationId"]
        self.service.turn(SCOPE, {"presetId": CARD, "conversationId": thread, "question": "follow-up"})
        self.assertEqual([t["text"] for t in plan.call[2]["history"]], ["hello plan", "plan reply"])
        plan.account = "different-account"
        with self.assertRaises(InputError):
            self.service.turn(SCOPE, {"presetId": CARD, "conversationId": thread, "question": "blocked"})

    def test_image_attachment_is_sent_as_a_vision_part(self):
        import base64
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        result = self.service.turn(SCOPE, {
            "presetId": CARD, "question": "what is this?",
            "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
        })
        self.assertEqual(result["reply"], "canned reply")
        user = [m for m in self.provider.requests[-1][2]["messages"] if m["role"] == "user"][-1]
        self.assertIsInstance(user["content"], list)
        self.assertEqual([p["type"] for p in user["content"]], ["text", "image_url"])
        self.assertEqual(user["content"][0]["text"], "what is this?")
        url = user["content"][1]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertTrue(url.endswith(png))

    def test_text_only_model_withholds_the_image_and_announces_it(self):
        import base64
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [MODEL], "vision": {MODEL: False}})
        result = self.service.turn(SCOPE, {
            "presetId": CARD, "question": "what is this?",
            "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
        })
        body = self.provider.requests[-1][2]
        # The base64 never reaches a model that cannot read it; the message stays text.
        self.assertNotIn(png, json.dumps(body))
        self.assertNotIn("image_url", json.dumps(body))
        user = [m for m in body["messages"] if m["role"] == "user"][-1]
        self.assertEqual(user["content"], "what is this?")
        self.assertIn("text only", result["attachmentNotice"])

    def test_card_model_absent_from_the_provider_still_reads_images_by_override(self):
        import base64
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        # The operator grants image support to a conversation-only card model the provider
        # never declares as an agent runtime.
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [], "vision": {"card/chat": True}})
        self.service.presets = FakePresets({CARD: {**self.card, "model": "card/chat"}})
        result = self.service.turn(SCOPE, {
            "presetId": CARD, "question": "what is this?",
            "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
        })
        self.assertEqual(result["reply"], "canned reply")
        self.assertNotIn("attachmentNotice", result)
        body = self.provider.requests[-1][2]
        self.assertEqual(body["model"], "card/chat")
        user = [m for m in body["messages"] if m["role"] == "user"][-1]
        self.assertEqual([p["type"] for p in user["content"]], ["text", "image_url"])
        self.assertTrue(user["content"][1]["image_url"]["url"].endswith(png))

    def test_unknown_vision_model_sends_the_image_and_learns_it_reads(self):
        import base64
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        # No override and no catalogue value: the store knows nothing about this model.
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [MODEL], "vision": {}})
        result = self.service.turn(SCOPE, {
            "presetId": CARD, "question": "what is this?",
            "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
        })
        # The image is sent optimistically instead of withheld pending an override.
        self.assertNotIn("attachmentNotice", result)
        user = [m for m in self.provider.requests[-1][2]["messages"] if m["role"] == "user"][-1]
        self.assertEqual([p["type"] for p in user["content"]], ["text", "image_url"])
        # The success is recorded, so the next turn sends images with no probe.
        self.assertEqual(self.store.get(self.provider_id)["detected_vision"], {MODEL: True})

    def test_image_unsupported_error_retries_text_only_and_learns_blindness(self):
        import base64
        from unittest.mock import patch
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [MODEL], "vision": {}})
        seen = []

        def fake(base_url, model, api_key, messages, **options):
            seen.append(messages)
            if len(seen) == 1:
                raise CompletionError(
                    "The completion provider request failed (HTTP 400). image input is not supported",
                    http_status=400, image_unsupported=True)
            return {"role": "assistant", "content": "no picture here"}

        with patch("simple_chat.chat_completion_message", side_effect=fake):
            result = self.service.turn(SCOPE, {
                "presetId": CARD, "question": "what is this?",
                "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
            })
        self.assertEqual(result["reply"], "no picture here")
        self.assertEqual(len(seen), 2, "exactly one text-only retry")
        first = [m for m in seen[0] if m["role"] == "user"][-1]
        self.assertEqual([p["type"] for p in first["content"]], ["text", "image_url"])
        retry = [m for m in seen[1] if m["role"] == "user"][-1]
        self.assertEqual(retry["content"], "what is this?")
        self.assertIn("text only", result["attachmentNotice"])
        self.assertEqual(self.store.get(self.provider_id)["detected_vision"], {MODEL: False})

    def test_a_stated_refusal_corrects_a_learned_vision_value(self):
        import base64
        from unittest.mock import patch
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        # The catalogue said images, but the endpoint actually refuses them.
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [], "vision": {}})
        self.store.record_vision(self.provider_id, MODEL, True)
        seen = []

        def fake(base_url, model, api_key, messages, **options):
            seen.append(messages)
            if len(seen) == 1:
                raise CompletionError(
                    "The completion provider request failed (HTTP 400). does not support image input",
                    http_status=400, image_unsupported=True)
            return {"role": "assistant", "content": "ok"}

        with patch("simple_chat.chat_completion_message", side_effect=fake):
            result = self.service.turn(SCOPE, {
                "presetId": CARD, "question": "what is this?",
                "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
            })
        self.assertEqual(result["reply"], "ok")
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.store.get(self.provider_id)["detected_vision"], {MODEL: False})

    def test_unknown_vision_model_retries_a_generic_http_failure_text_only(self):
        import base64
        from unittest.mock import patch
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [MODEL], "vision": {}})
        seen = []

        def fake(base_url, model, api_key, messages, **options):
            seen.append(messages)
            if len(seen) == 1:
                # The Mercury proxy answers a refusal with a generic 502 body.
                raise CompletionError("The completion provider request failed (HTTP 502).",
                                      http_status=502)
            return {"role": "assistant", "content": "text only answer"}

        with patch("simple_chat.chat_completion_message", side_effect=fake):
            result = self.service.turn(SCOPE, {
                "presetId": CARD, "question": "what is this?",
                "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
            })
        self.assertEqual(result["reply"], "text only answer")
        self.assertEqual(len(seen), 2)
        self.assertIn("text only", result["attachmentNotice"])
        self.assertEqual(self.store.get(self.provider_id)["detected_vision"], {MODEL: False})

    def test_a_learned_blind_model_withholds_the_image_next_turn(self):
        import base64
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48).decode()
        self.store.configure({"id": self.provider_id, "name": "Local", "baseUrl": self.provider.base_url,
                              "models": [MODEL], "vision": {}})
        self.store.record_vision(self.provider_id, MODEL, False)
        result = self.service.turn(SCOPE, {
            "presetId": CARD, "question": "what is this?",
            "files": [{"name": "shot.png", "mime": "image/png", "data": png}],
        })
        body = self.provider.requests[-1][2]
        self.assertNotIn("image_url", json.dumps(body))
        self.assertNotIn(png, json.dumps(body))
        self.assertIn("text only", result["attachmentNotice"])

    def test_text_attachment_still_injected_as_text(self):
        self.service.turn(SCOPE, {
            "presetId": CARD, "question": "summarize",
            "files": [{"name": "notes.txt", "mime": "text/plain", "text": "hello notes"}],
        })
        messages = self.provider.requests[-1][2]["messages"]
        self.assertIn("hello notes", json.dumps(messages))
        user = [m for m in messages if m["role"] == "user"][-1]
        self.assertEqual(user["content"], "summarize")

    def test_clear_empties_the_card(self):
        self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})
        self.service.clear(SCOPE, CARD)
        self.assertEqual(self.service.conversation(SCOPE, CARD)["turns"], [])

    def test_card_without_endpoint_is_rejected(self):
        self.service = SimpleChat(self.root, FakeLibrary(self.root),
                                  FakePresets({CARD: {**self.card, "endpoint": None}}), self.store)
        with self.assertRaises(InputError):
            self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})

    def test_internet_on_offers_web_tools(self):
        # The card's internet flag (not a request field) decides whether the web
        # tools are offered; the model searches itself instead of being fed
        # results injected from the user's message.
        online = {**self.card, "internet": True}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: online}), self.store)
        service.turn(SCOPE, {"presetId": CARD, "question": "hi"})
        names = [t["function"]["name"] for t in (self.provider.requests[-1][2].get("tools") or [])]
        self.assertIn("recall_memories", names)
        self.assertIn("web_search", names)
        self.assertIn("web_fetch", names)
        # Context is just the orientation system message + the user turn.
        self.assertEqual([m["role"] for m in self.provider.requests[-1][2]["messages"]], ["system", "user"])

    def test_internet_off_omits_web_tools(self):
        offline = {**self.card, "internet": False}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: offline}), self.store)
        service.turn(SCOPE, {"presetId": CARD, "question": "hi"})
        names = [t["function"]["name"] for t in (self.provider.requests[-1][2].get("tools") or [])]
        self.assertNotIn("web_search", names)
        self.assertNotIn("web_fetch", names)
        self.assertIn("recall_memories", names)

    def test_web_search_tool_returns_results(self):
        stub = StubSearchServer()
        self.addCleanup(stub.close)
        old = os.environ.get("CONTROL_ROOM_SEARXNG_URL")
        os.environ["CONTROL_ROOM_SEARXNG_URL"] = stub.base_url
        self.addCleanup(lambda: os.environ.__setitem__("CONTROL_ROOM_SEARXNG_URL", old)
                        if old is not None else os.environ.pop("CONTROL_ROOM_SEARXNG_URL", None))
        import web_search
        self._ddg = web_search._duckduckgo
        web_search._duckduckgo = lambda *a, **k: []  # stay hermetic: use the SearXNG stub
        self.addCleanup(lambda: setattr(web_search, "_duckduckgo", self._ddg))
        online = {**self.card, "internet": True}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: online}), self.store)
        out = service._run_tool_call(SCOPE, "web_search", {"query": "quantum reactor"})
        self.assertIn(stub.base_url, out)

    def test_subscription_search_progress_and_saved_sources(self):
        from unittest.mock import Mock, patch
        from uuid import uuid4
        key = str(uuid4())
        self.card.update(endpoint=None, cli="codex", provider="chatgpt-plan", internet=True)
        self.service.plan = plan = Mock()
        plan.credentials_for_model.return_value = ("plan-secret", "account")
        self.service.library.identity = lambda scope: None
        url = "https://example.org/doc"

        def search(query, count):
            events = self.service.activity(SCOPE, key)["events"]
            self.assertEqual(events[-1]["status"], "running")
            self.assertEqual(self.service.activity("other", key)["events"], [])
            return ([{"url": url, "title": "Doc", "snippet": "example"}], "ok")

        def reply(*args, web_tools, web_call, **options):
            self.assertEqual({t["function"]["name"] for t in web_tools}, {"web_search", "web_fetch", "check_search"})
            self.assertNotIn("recall", options)
            self.assertIn("Doc", web_call("web_search", {"query": "first"}))
            self.assertIn("Doc", web_call("web_search", {"query": "refined"}))
            self.assertIn("page content", web_call("web_fetch", {"url": url}))
            self.assertIn("failed", web_call("web_fetch", {"url": url + "/bad"}))
            self.assertIn("empty", web_call("web_fetch", {"url": url + "/blank"}))
            self.assertIn("Credential", web_call("web_search", {"query": "plan-secret"}))
            return "done", [], None

        plan.ask.side_effect = reply
        with patch("web_search.search_with_status", side_effect=search), patch("web_search.fetch_details",
                side_effect=[("page content", "ok", True), ("", "failed", False), ("", "empty", False)]):
            result = self.service.turn(SCOPE, {"presetId": CARD, "question": "look", "requestId": key,
                                               "conversationId": None, "remember": False})
        self.assertEqual(self.service.activity(SCOPE, key)["events"], [])
        saved = self.service.history(SCOPE, CARD, result["conversationId"])["turns"][-1]
        self.assertEqual(saved["sources"], [{"title": "Doc", "url": url, "opened": True, "truncated": True}])
        self.assertEqual([e["status"] for e in saved["webActivity"]], ["ok", "ok", "ok", "failed", "empty"])
        self.assertNotIn("page content", json.dumps(saved))

    def test_tool_limit_requests_final_answer_without_tools(self):
        from unittest.mock import patch
        call = {"id": "x", "function": {"name": "web_search", "arguments": '{}'}}
        with patch("simple_chat.chat_completion_message", side_effect=[{"tool_calls": [call]}]*5 +
                   [{"content": "done"}]) as provider:
            result = self.service.turn(SCOPE, {"presetId": CARD, "question": "test"})
        self.assertEqual(result["reply"], "done")
        self.assertIsNone(provider.call_args.kwargs["tools"])
        self.assertIn("Tool use has ended", provider.call_args.args[3][0]["content"])

    def test_text_tool_request_never_executed_or_saved(self):
        from unittest.mock import patch
        self.card["internet"] = True
        leak = {"content": "  <tool_call>\n<function=web_search>\n<parameter=query>test</parameter></function></tool_call>"}
        with patch("simple_chat.chat_completion_message", side_effect=[leak, leak, leak, {"content":"done"}]), \
                patch("web_search.search_with_status") as search:
            with self.assertRaisesRegex(InputError, "final answer"):
                self.service.turn(SCOPE, {"presetId": CARD, "question": "test"})
            result = self.service.turn(SCOPE, {"presetId": CARD, "question": "test"})
        search.assert_not_called()
        self.assertEqual([t["text"] for t in result["turns"]], ["test", "done"])

    def test_disabled_card_cannot_call_unadvertised_web_tool(self):
        from unittest.mock import patch
        call = {"id": "x", "function": {"name": "web_search", "arguments": '{"query":"test"}'}}
        with patch("simple_chat.chat_completion_message", side_effect=[{"tool_calls": [call]},
                   {"content": "done"}]), patch("web_search.search_with_status") as search:
            result = self.service.turn(SCOPE, {"presetId": CARD, "question": "test"})
        search.assert_not_called()
        self.assertEqual(result["webActivity"], [])

    def test_executed_tool_receipts_survive_a_silent_model(self):
        # A tool ran, then the model produced no closing answer twice: the
        # receipt is disclosed and persisted instead of being discarded behind a
        # "retry" error, and nothing is replayed.
        from unittest.mock import patch
        online = {**self.card, "internet": True}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: online}), self.store)
        call = {"id": "x", "function": {"name": "web_search", "arguments": '{"query":"quantum"}'}}
        hits = [{"url": "https://example.org/reactor", "title": "Reactor", "snippet": "snippet text"}]
        with patch("simple_chat.chat_completion_message",
                   side_effect=[{"tool_calls": [call]}, {"content": ""}, {"content": ""}]), \
                patch("web_search.search_with_status", return_value=(hits, "ok")) as search:
            result = service.turn(SCOPE, {"presetId": CARD, "question": "look it up"})
            self.assertEqual(search.call_count, 1)
            reply = result["reply"]
            self.assertIn("web_search (ran)", reply)
            self.assertIn("example.org/reactor", reply)
            self.assertNotIn("Please retry", reply)
            self.assertEqual([event["status"] for event in result["webActivity"]], ["ok"])
            self.assertEqual(result["sources"][0]["url"], "https://example.org/reactor")
            self.assertEqual([(turn["role"], turn["text"]) for turn in result["turns"]],
                             [("user", "look it up"), ("assistant", reply)])
            # The conversation stays usable: the next turn carries the disclosure.
            with patch("simple_chat.chat_completion_message", return_value={"content": "after"}) as provider:
                follow = service.turn(SCOPE, {"presetId": CARD, "question": "continue"})
            self.assertEqual(follow["reply"], "after")
            self.assertIn(reply, [m["content"] for m in provider.call_args.args[3]
                                  if m.get("role") == "assistant"])
            self.assertEqual(search.call_count, 1)

    def test_unverified_tool_execution_is_disclosed_not_replayed(self):
        from unittest.mock import patch
        online = {**self.card, "internet": True}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: online}), self.store)
        call = {"id": "x", "function": {"name": "web_fetch", "arguments": '{"url":"https://example.org/page"}'}}
        with patch("simple_chat.chat_completion_message",
                   side_effect=[{"tool_calls": [call]}, {"content": ""}, {"content": ""}]), \
                patch("web_search.fetch_details", side_effect=RuntimeError("connection reset")) as fetch:
            result = service.turn(SCOPE, {"presetId": CARD, "question": "fetch it"})
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("web_fetch (may have run; no verified result)", result["reply"])
        self.assertNotIn("Please retry", result["reply"])

    def test_refused_tool_call_is_disclosed_without_executing(self):
        from unittest.mock import patch
        call = {"id": "x", "function": {"name": "web_search", "arguments": '{"query":"private"}'}}
        with patch("simple_chat.chat_completion_message",
                   side_effect=[{"tool_calls": [call]}, {"content": ""}, {"content": ""}]), \
                patch("web_search.search_with_status") as search:
            result = self.service.turn(SCOPE, {"presetId": CARD, "question": "search"})
        search.assert_not_called()
        self.assertIn("web_search (not run)", result["reply"])
        self.assertIn("Web tool unavailable for this card.", result["reply"])
        self.assertNotIn("Please retry", result["reply"])
        self.assertEqual(result["webActivity"], [])

    def test_tool_requested_after_tool_use_ended_is_never_replayed(self):
        from unittest.mock import patch
        online = {**self.card, "internet": True}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: online}), self.store)
        call = {"id": "x", "function": {"name": "web_search", "arguments": '{"query":"once"}'}}
        again = {"id": "y", "function": {"name": "web_search", "arguments": '{"query":"again"}'}}
        hits = [{"url": "https://example.org/one", "title": "One", "snippet": "s"}]
        with patch("simple_chat.chat_completion_message",
                   side_effect=[{"tool_calls": [call]}, {"content": ""}, {"tool_calls": [again]}]), \
                patch("web_search.search_with_status", return_value=(hits, "ok")) as search:
            result = service.turn(SCOPE, {"presetId": CARD, "question": "search once"})
        self.assertEqual(search.call_count, 1)
        self.assertIn("that was not run", result["reply"])

    def test_empty_reply_with_no_tool_call_reports_a_safe_retry(self):
        from unittest.mock import patch
        with patch("simple_chat.chat_completion_message",
                   side_effect=[{"content": ""}, {"content": ""}]), \
                patch("web_search.search_with_status") as search:
            with self.assertRaises(InputError) as caught:
                self.service.turn(SCOPE, {"presetId": CARD, "question": "hello"})
        self.assertIn("final answer", str(caught.exception))
        self.assertIn("Nothing was sent to a tool", str(caught.exception))
        self.assertNotIn("after tool use", str(caught.exception))
        search.assert_not_called()
        self.assertEqual(self.service.conversation(SCOPE, CARD)["turns"], [])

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

    def test_compaction_summarizes_old_turns_keeps_recent_verbatim(self):
        # Tiny budget forces compaction on the third turn; keep_recent stays 2.
        old = {k: os.environ.get(k) for k in ("CONTROL_ROOM_CHAT_COMPACT_TOKENS", "CONTROL_ROOM_CHAT_KEEP_RECENT")}
        os.environ["CONTROL_ROOM_CHAT_COMPACT_TOKENS"] = "15"
        os.environ["CONTROL_ROOM_CHAT_KEEP_RECENT"] = "2"
        try:
            service = SimpleChat(self.root, FakeLibrary(self.root),
                                 FakePresets({CARD: self.card}), self.store)
            service.turn(SCOPE, {"presetId": CARD, "question": "question one about alpha"})
            service.turn(SCOPE, {"presetId": CARD, "question": "question two about beta"})
            # Third turn must fold turn-1's exchange into a running summary.
            before = len(self.provider.requests)
            service.turn(SCOPE, {"presetId": CARD, "question": "question three about gamma"})
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        new_requests = self.provider.requests[before:]
        self.assertEqual(len(new_requests), 2, "compaction adds one summary completion")

        # One request is the summary call (its system prompt is SUMMARY_SYSTEM).
        summary_calls = [b for _, _, b in new_requests
                         if b["messages"][0]["role"] == "system"
                         and b["messages"][0]["content"] == SUMMARY_SYSTEM]
        self.assertEqual(len(summary_calls), 1)
        transcript = summary_calls[0]["messages"][1]["content"]
        # The folded turns (turn one) are handed to the summarizer.
        self.assertIn("question one about alpha", transcript)

        # The answer request carries a summary system message and keeps the last
        # two messages (turn two + the new question) verbatim.
        answer_req = [b for _, _, b in new_requests
                      if b["messages"][-1]["content"] == "question three about gamma"][0]
        contents = [m["content"] for m in answer_req["messages"]]
        self.assertTrue(any("Summary of earlier conversation" in c for c in contents if isinstance(c, str)))
        role_contents = [m["content"] for m in answer_req["messages"] if m["role"] in ("user", "assistant")]
        # The very old first exchange is no longer its own message (folded away)…
        self.assertNotIn("question one about alpha", role_contents)
        # …while the recent second exchange and the new question remain verbatim.
        self.assertIn("question two about beta", role_contents)
        self.assertEqual(role_contents[-1], "question three about gamma")



class MemoryLibrary(FakeLibrary):
    """A library that reports an identity and returns one recalled memory."""

    def __init__(self, root):
        super().__init__(root)
        self.queried = []

    def identity(self, scope):
        return {"id": "a" * 32, "name": "Ninereeds"}

    def memories(self, scope, query="", *, limit=4, attribution=None):
        self.queried.append(query)
        return [{"id": "m1", "text": "Andi lives in Noda, Japan."}]


class ToolCallProvider:
    """Serves a recall_memories tool_call first, then a final answer once a tool result arrives."""

    def __init__(self):
        outer = self
        self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                outer.requests.append(body)
                has_tool = any(m.get("role") == "tool" for m in body.get("messages", []))
                if has_tool:
                    message = {"role": "assistant", "content": "Andi lives in Noda, Japan."}
                else:
                    message = {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {
                            "name": "recall_memories", "arguments": json.dumps({"query": "where does andi live"})}}]}
                payload = json.dumps({"choices": [{"message": message}]}).encode()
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


class MemoryToolTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "local datagrams")
    def test_activity_shows_only_executed_tools_and_omits_recall_contents(self):
        from unittest.mock import patch
        from simple_chat import WebActivity

        activity = WebActivity()
        activity.event_socket = str(self.root / "events")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(activity.event_socket)
            receiver.settimeout(1)
            service = SimpleChat(self.root, MemoryLibrary(self.root), FakePresets({}), OpenAICompatible(self.root))
            options = dict(activity=activity, web_refusal=lambda *_: "disabled", permitted=lambda: True,
                           recent=None, delivered=[])
            service._call_tool(SCOPE, "web_search", {"query": "refused"}, **options)
            service._call_tool(SCOPE, "recall_memories", {"query": "private"}, **options)
            self.assertEqual(json.loads(receiver.recv(4096)), ["recall_memories", ""])
            with patch("web_search.search_with_status", return_value=([], "ok")):
                activity.run("web_search", {"query": "forecast"})
            self.assertEqual(json.loads(receiver.recv(4096)), ["web_search", "forecast"])
        self.assertEqual(activity.stats(), {"toolCalls": 2, "memoryLookups": 1, "recalling": False})
        activity.tool_started("recall_memories")  # Listener disappeared, execution is unaffected.

    def test_plan_lookup_counts_empty_results_and_clears_live_status(self):
        from recall_tools import RecallTools
        from simple_chat import WebActivity

        activity = WebActivity()

        def recent():
            self.assertEqual(activity.stats(), {"toolCalls": 1, "memoryLookups": 1, "recalling": True})
            return []

        tools = RecallTools(None, SCOPE, lambda *_: None, recent=recent, lookup=activity.lookup)
        tools.call("recall", {"query": ""})
        self.assertEqual(activity.stats(), {"toolCalls": 1, "memoryLookups": 1, "recalling": False})
        self.assertEqual(activity.snapshot(), [])

    def test_recall_tool_loop_feeds_results_back(self):
        provider = ToolCallProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(self.root)
        pid = store.configure({"name": "Tool", "baseUrl": provider.base_url, "apiKey": "sk-t"})["id"]
        card = {"id": CARD, "name": "Chatty", "endpoint": pid, "model": MODEL,
                "cli": None, "internet": False}
        library = MemoryLibrary(self.root)
        service = SimpleChat(self.root, library, FakePresets({CARD: card}), store)
        result = service.turn(SCOPE, {"presetId": CARD, "question": "where does Andi live?"})
        self.assertEqual(result["reply"], "Andi lives in Noda, Japan.")
        self.assertEqual(result["activityStats"], {"toolCalls": 1, "memoryLookups": 1, "recalling": False})
        # the model called the tool, we ran it, and fed the result back
        self.assertTrue(any(m.get("role") == "tool" for m in provider.requests[-1]["messages"]))
        self.assertTrue(library.queried)
        self.assertIn("Noda", provider.requests[-1]["messages"][-1]["content"])
        # the model was offered the tool
        self.assertTrue(any(t.get("function", {}).get("name") == "recall_memories"
                            for t in provider.requests[0].get("tools", [])))


class MemoryNoInjectionTest(unittest.TestCase):
    """Retrieval is the recall_memories tool only — nothing is injected.

    With a memory-backed library but a provider that answers without calling the
    tool, the model must see ONLY orientation + identity anchor: no passive
    "Relevant memories" excerpts, and the library is never queried for them.
    """

    def test_no_passive_memory_injection(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = EchoProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(root)
        pid = store.configure({"name": "Local", "baseUrl": provider.base_url, "apiKey": "sk-test"})["id"]
        card = {"id": CARD, "name": "Chatty", "endpoint": pid, "model": MODEL,
                "cli": None, "runtimeId": pid, "provider": "openai-compatible",
                "internet": False, "effort": None}
        library = MemoryLibrary(root)
        service = SimpleChat(root, library, FakePresets({CARD: card}), store)
        service.turn(SCOPE, {"presetId": CARD, "question": "where does Andi live?"})
        system = provider.requests[-1][2]["messages"][0]
        self.assertEqual(system["role"], "system")
        self.assertNotIn("Relevant memories", system["content"])
        self.assertNotIn("Noda", system["content"])
        # The provider never called the tool, so the library was never queried
        # for recalled text (no passive retrieval behind the model's back).
        self.assertEqual(library.queried, [])


class FakeProcessing:
    """Records enqueue calls without running the writer/reviewer pipeline."""

    def __init__(self):
        self.enqueued = []

    def enqueue(self, db, turn):
        self.enqueued.append(turn)

    def close(self):
        pass


class ConversationsLibrary(FakeLibrary):
    """Minimal library surface a real Conversations needs, with no personal_ai."""

    def identity(self, scope):
        return None

    def personal_ai(self):
        return None

    def capture(self, scope, value, *, operation_id=None, source="control-room", provenance=None):
        return {"id": str(operation_id)}


class CardMemoryWriteTest(unittest.TestCase):
    """A completed card turn lands in the shared Conversations store and is
    enqueued to memory processing — the same write path the IDE uses."""

    def test_completed_turn_recorded_and_enqueued(self):
        from conversations import Conversations

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = EchoProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(root)
        pid = store.configure({"name": "Local", "baseUrl": provider.base_url, "apiKey": "sk-test"})["id"]
        card = {"id": CARD, "name": "Chatty", "endpoint": pid, "model": MODEL,
                "cli": None, "runtimeId": pid, "provider": "openai-compatible",
                "internet": False, "effort": None}
        library = ConversationsLibrary(root)
        conversations = Conversations(library, root)
        self.addCleanup(conversations.close)
        processing = FakeProcessing()
        conversations.memory_processing = processing

        service = SimpleChat(root, library, FakePresets({CARD: card}), store,
                             conversations=conversations)
        result = service.turn(SCOPE, {"presetId": CARD, "question": "remember this"})
        self.assertEqual(result["reply"], "canned reply")

        chat_id = SimpleChat._card_chat_id(CARD)
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            chat = db.execute("SELECT id, title FROM chats WHERE id=?", (chat_id,)).fetchone()
            self.assertIsNotNone(chat, "a chat row must exist for the card")
            turn = db.execute("SELECT question, answer, state FROM turns WHERE chat=?",
                              (chat_id,)).fetchone()
        self.assertIsNotNone(turn)
        self.assertEqual(turn["state"], "complete")
        self.assertEqual(turn["question"], "remember this")
        self.assertEqual(turn["answer"], "canned reply")
        # the completed turn was enqueued to memory processing
        self.assertEqual(len(processing.enqueued), 1)

    def _card_service(self, *, sealed=None, omit_seal=False):
        from conversations import Conversations
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = EchoProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(root)
        pid = store.configure({"name": "Local", "baseUrl": provider.base_url, "apiKey": "sk-test"})["id"]
        card = {"id": CARD, "name": "Chatty", "endpoint": pid, "model": MODEL,
                "cli": None, "runtimeId": pid, "provider": "openai-compatible",
                "internet": False, "effort": None}
        if not omit_seal:
            card["sealedAt"] = sealed
            card["sealOrigin"] = "seal" if sealed else None
        library = ConversationsLibrary(root)
        conversations = Conversations(library, root)
        self.addCleanup(conversations.close)
        processing = FakeProcessing()
        conversations.memory_processing = processing
        service = SimpleChat(root, library, FakePresets({CARD: card}), store,
                             conversations=conversations)
        return root, service, processing

    def test_session_remember_false_does_not_record_or_enqueue(self):
        root, service, processing = self._card_service()
        result = service.turn(SCOPE, {"presetId": CARD, "question": "off the record", "remember": False})
        self.assertEqual(result["reply"], "canned reply")
        # No memory write, so nothing is enqueued to processing (no jobs row).
        self.assertEqual(processing.enqueued, [])
        # And no turn row was written into the shared Conversations store.
        db_path = root / f"chat-{SCOPE}.sqlite3"
        if db_path.exists():
            with closing(sqlite3.connect(db_path)) as db, db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)

    def test_session_remember_true_records_and_enqueues(self):
        root, service, processing = self._card_service()
        result = service.turn(SCOPE, {"presetId": CARD, "question": "on the record", "remember": True})
        self.assertEqual(result["reply"], "canned reply")
        self.assertEqual(len(processing.enqueued), 1)
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT question, answer, state FROM turns").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "complete")
        self.assertEqual(row["question"], "on the record")

    def test_remember_must_be_a_boolean(self):
        _root, service, _processing = self._card_service()
        with self.assertRaises(InputError):
            service.turn(SCOPE, {"presetId": CARD, "question": "hi", "remember": "yes"})

    def test_completed_turn_records_model_provenance(self):
        root, service, processing = self._card_service()
        result = service.turn(SCOPE, {"presetId": CARD, "question": "who wrote me"})
        self.assertEqual(result["reply"], "canned reply")
        self.assertEqual(len(processing.enqueued), 1)
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            turn = db.execute("SELECT id FROM turns").fetchone()
            row = db.execute("SELECT snapshot FROM turn_provenance WHERE turn=?", (turn["id"],)).fetchone()
        self.assertIsNotNone(row, "a card-chat turn must record its provenance")
        snapshot = json.loads(row["snapshot"])
        self.assertEqual(snapshot["origin"], "chat")
        self.assertEqual(snapshot["turnId"], turn["id"])
        self.assertEqual(snapshot["conversationId"], SimpleChat._card_chat_id(CARD))
        self.assertEqual(snapshot["model"], MODEL)
        self.assertEqual(snapshot["provider"], "openai-compatible")
        self.assertEqual(snapshot["modelProvider"], "Local")
        self.assertEqual(snapshot["presetId"], CARD)
        self.assertEqual(snapshot["core"], "Chatty")
        self.assertEqual(snapshot["runtime"], "card-chat")
        self.assertEqual(snapshot["corePreset"]["id"], CARD)
        # An unsealed card's run is recorded as unsealed, with the projection's
        # seal fields, so a later reader can judge whether it may be stale.
        self.assertIs(snapshot["coreSealed"], False)
        self.assertIsNone(snapshot["corePreset"]["sealedAt"])
        self.assertIsNone(snapshot["corePreset"]["sealOrigin"])
        self.assertIn("startedAt", snapshot)
        self.assertIn("completedAt", snapshot)

    def _snapshot(self, root):
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            turn = db.execute("SELECT id FROM turns").fetchone()
            row = db.execute("SELECT snapshot FROM turn_provenance WHERE turn=?", (turn["id"],)).fetchone()
        return json.loads(row["snapshot"])

    def test_a_sealed_card_records_its_seal_state_and_origin(self):
        sealed = "2026-01-01T00:00:00+00:00"
        root, service, _processing = self._card_service(sealed=sealed)
        service.turn(SCOPE, {"presetId": CARD, "question": "sealed run"})
        snapshot = self._snapshot(root)
        self.assertIs(snapshot["coreSealed"], True)
        self.assertEqual(snapshot["corePreset"]["sealedAt"], sealed)
        self.assertEqual(snapshot["corePreset"]["sealOrigin"], "seal")

    def test_an_unrecorded_seal_stays_unknown(self):
        root, service, _processing = self._card_service(omit_seal=True)
        service.turn(SCOPE, {"presetId": CARD, "question": "no seal field"})
        snapshot = self._snapshot(root)
        # Without the projection's seal field the state is unknown: the
        # authoritative top-level key is absent (the copied corePreset reports
        # null placeholders, which is not a claim of being unsealed).
        self.assertNotIn("coreSealed", snapshot)

    def test_remember_false_records_no_provenance(self):
        root, service, processing = self._card_service()
        service.turn(SCOPE, {"presetId": CARD, "question": "off the record", "remember": False})
        self.assertEqual(processing.enqueued, [])
        db_path = root / f"chat-{SCOPE}.sqlite3"
        if db_path.exists():
            with closing(sqlite3.connect(db_path)) as db, db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM turn_provenance").fetchone()[0], 0)

    def test_successive_turns_share_one_chat(self):
        from conversations import Conversations

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = EchoProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(root)
        pid = store.configure({"name": "Local", "baseUrl": provider.base_url, "apiKey": "sk-test"})["id"]
        card = {"id": CARD, "name": "Chatty", "endpoint": pid, "model": MODEL,
                "cli": None, "runtimeId": pid, "provider": "openai-compatible",
                "internet": False, "effort": None}
        library = ConversationsLibrary(root)
        conversations = Conversations(library, root)
        self.addCleanup(conversations.close)
        conversations.memory_processing = FakeProcessing()
        service = SimpleChat(root, library, FakePresets({CARD: card}), store,
                             conversations=conversations)
        service.turn(SCOPE, {"presetId": CARD, "question": "one"})
        service.turn(SCOPE, {"presetId": CARD, "question": "two"})
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            chats = db.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            turns = db.execute("SELECT COUNT(*) FROM turns WHERE state='complete'").fetchone()[0]
        self.assertEqual(chats, 1, "every turn from one card lands in the one chat")
        self.assertEqual(turns, 2)

    def test_memory_write_failure_does_not_break_reply(self):
        class BoomProcessing:
            def enqueue(self, db, turn):
                raise RuntimeError("memory pipeline down")

            def close(self):
                pass

        from conversations import Conversations

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = EchoProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(root)
        pid = store.configure({"name": "Local", "baseUrl": provider.base_url, "apiKey": "sk-test"})["id"]
        card = {"id": CARD, "name": "Chatty", "endpoint": pid, "model": MODEL,
                "cli": None, "runtimeId": pid, "provider": "openai-compatible",
                "internet": False, "effort": None}
        library = ConversationsLibrary(root)
        conversations = Conversations(library, root)
        self.addCleanup(conversations.close)
        conversations.memory_processing = BoomProcessing()
        service = SimpleChat(root, library, FakePresets({CARD: card}), store,
                             conversations=conversations)
        result = service.turn(SCOPE, {"presetId": CARD, "question": "still works?"})
        self.assertEqual(result["reply"], "canned reply")


class CrossCardConversationUidTest(unittest.TestCase):
    """A conversation UID moves across cards with UID-based continuation.

    The new card sees the same captured conversation's latest exchange,
    regardless of which card's local branch was active before; existing
    per-card isolation remains when conversationUid is absent.
    """

    def _service(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = EchoProvider()
        self.addCleanup(provider.close)
        store = OpenAICompatible(root)
        pid = store.configure({"name": "Local", "baseUrl": provider.base_url, "apiKey": "sk-test"})["id"]
        card_a = {"id": CARD, "name": "Card A", "endpoint": pid, "model": MODEL, "cli": None,
                  "runtimeId": pid, "provider": "openai-compatible", "internet": False, "effort": None}
        card_b = {**card_a, "id": "d" * 32, "name": "Card B"}
        from conversations import Conversations

        class IdentityLibrary(ConversationsLibrary):
            def identity(self, scope):
                return {"id": "e" * 32, "name": "Mercury"}

            def personal_ai(self, scope=None):
                return {"id": scope, "name": "Mercury"}

        library = IdentityLibrary(root)
        conversations = Conversations(library, root)
        self.addCleanup(conversations.close)
        processing = FakeProcessing()
        conversations.memory_processing = processing
        service = SimpleChat(root, library, FakePresets({CARD: card_a, "d" * 32: card_b}), store,
                             conversations=conversations)
        return root, service, provider, CARD, "d" * 32, conversations

    @staticmethod
    def _seal(root, scope, uid):
        chat_id = SimpleChat._card_chat_id(uid)
        with closing(sqlite3.connect(root / f"chat-{scope}.sqlite3")) as db, db:
            turn = db.execute("SELECT id FROM turns WHERE chat=? ORDER BY rowid DESC LIMIT 1", (chat_id,)).fetchone()
            self_turn = turn["id"] if isinstance(turn, sqlite3.Row) else turn[0]
            db.execute("UPDATE outbox SET state='sealed', receipt='rcpt-'||role||'-'||part WHERE turn=?",
                       (self_turn,))
            db.commit()
        return chat_id

    def test_native_chat_only_receives_latest_sealed_exchange(self):
        from unittest.mock import Mock
        from uuid import uuid4

        root, service, provider, card, other, conversations = self._service()
        service.presets.by_id[card].update(provider="configured", cli="codex", runtimeId="codex")
        seen = []

        def start(scope, workspace, path, prior, question, memories, **options):
            self.assertIsNone(prior)
            self.assertEqual(memories, [])
            chat, turn = uuid4().hex, uuid4().hex
            seen.append((question, options["recall_ids"], chat))
            conversations.begin_native(scope, chat, turn, question)
            conversations.finish_native(scope, chat, turn, "complete", "reply", capture=False)
            return dict(sessionId=turn, conversationId=chat)

        from contextlib import nullcontext
        service.library.identity_guard = lambda scope: nullcontext(service.library.identity(scope))
        service.codex = Mock(start=start)
        service.codex.events.return_value = dict(status="completed", cursor=1)
        uid = None
        for index, selected in enumerate([card, card, other, card]):
            request = dict(presetId=selected, conversationId=uid, question=f"message {index}")
            if uid:
                request["conversationUid"] = uid
            result = service.turn(SCOPE, request)
            uid = result["conversationId"]
            chat = self._seal(root, SCOPE, uid)
            with conversations.db(SCOPE) as db:
                db.execute("UPDATE outbox SET receipt=?||role WHERE turn=("
                           "SELECT id FROM turns WHERE chat=? ORDER BY rowid DESC LIMIT 1)",
                           (str(index), chat))
        self.assertEqual([(q, ids) for q, ids, _ in seen], [
            ("message 0", []), ("message 1", ["0user", "0assistant"]),
            ("message 3", ["2user", "2assistant"])])
        self.assertEqual(len({chat for _, _, chat in seen}), 3)
        self.assertEqual(len(provider.requests), 1)

    def test_uid_continuation_switches_effort_and_records_each_request(self):
        from unittest.mock import patch

        root, service, provider, first, second, conversations = self._service()
        for key, effort in [(first, "low"), (second, "high")]:
            service.presets.get(key).update(model="gpt-5", effort=effort)
        uid = None
        # Substitute only the test destination in the policy. All three
        # requests are serialized and delivered to the real loopback handler.
        with patch.dict("reasoning_effort.API_LEVELS", {provider.base_url: {"gpt-5": ("low", "high")}}):
            for key in (first, second, first):
                request = dict(presetId=key, question="hello", conversationId=uid)
                if uid:
                    request["conversationUid"] = uid
                uid = service.turn(SCOPE, request)["conversationId"]
                chat = self._seal(root, SCOPE, uid)
        levels = ["low", "high", "low"]
        self.assertEqual([body["reasoning_effort"] for _, _, body in provider.requests], levels)
        snapshots = [row["provenance"] for row in conversations.read(SCOPE, chat)["turns"]]
        self.assertEqual([row["configuredEffort"] for row in snapshots], levels)
        self.assertEqual([row["transmittedEffort"] for row in snapshots], levels)
        self.assertTrue(all(row["effectiveEffort"] == "unknown" for row in snapshots))

    def test_uid_continuation_moves_to_new_card_and_does_not_revive_old_branch(self):
        root, service, provider, card_a, card_b, conversations = self._service()
        # An older per-card branch with its own thread exists on card A.
        old = service.turn(SCOPE, {"presetId": card_a, "conversationId": None, "question": "old branch"})
        old_uid = old["conversationId"]
        self._seal(root, SCOPE, old_uid)
        # Current conversation branch on card A.
        first = service.turn(SCOPE, {"presetId": card_a, "conversationId": None, "question": "current topic"})
        uid = first["conversationId"]
        self.assertNotEqual(uid, old_uid)
        old_chat = self._seal(root, SCOPE, uid)
        # Switch core/card while keeping the same conversation UID.
        second = service.turn(SCOPE, {"presetId": card_b, "conversationId": uid,
                                      "conversationUid": uid, "question": "follow on new core"})
        self.assertEqual(second["conversationId"], uid)
        self.assertEqual(second["conversationUid"], uid)
        system = provider.requests[-1][2]["messages"][0]["content"]
        self.assertIn("[Continuation]", system)
        self.assertNotIn("[New session]", system)
        # The captured exchange continued in the same UID chat, not a card branch.
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chats WHERE id=?", (old_chat,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns WHERE chat=?", (old_chat,)).fetchone()[0], 2)
            rows = db.execute("SELECT question,answer FROM turns WHERE chat=? ORDER BY rowid", (old_chat,)).fetchall()
            self.assertEqual([r[0] for r in rows], ["current topic", "follow on new core"])
        # Switching back to card A continues the same current UID/latest exchange.
        self._seal(root, SCOPE, uid)
        third = service.turn(SCOPE, {"presetId": card_a, "conversationId": uid,
                                     "conversationUid": uid, "question": "back on first card"})
        self.assertEqual(third["conversationId"], uid)
        system = provider.requests[-1][2]["messages"][0]["content"]
        self.assertIn("[Continuation]", system)
        self._seal(root, SCOPE, uid)
        # Old per-card branch never got new turns or became the continuation branch.
        with closing(sqlite3.connect(root / f"chat-{SCOPE}.sqlite3")) as db, db:
            old_turns = db.execute("SELECT COUNT(*) FROM turns WHERE chat=?",
                                   (SimpleChat._card_chat_id(old_uid),)).fetchone()[0]
            self.assertEqual(old_turns, 1)
            uid_turns = db.execute("SELECT COUNT(*) FROM turns WHERE chat=?", (old_chat,)).fetchone()[0]
            self.assertEqual(uid_turns, 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chats").fetchone()[0], 2)

    def test_without_conversation_uid_cross_card_thread_is_still_rejected(self):
        root, service, provider, card_a, card_b, conversations = self._service()
        first = service.turn(SCOPE, {"presetId": card_a, "conversationId": None, "question": "isolated"})
        with self.assertRaises(InputError):
            service.turn(SCOPE, {"presetId": card_b, "conversationId": first["conversationId"],
                                 "question": "must reject"})


class _StubModels:
    """Reports every card's binding as requiring consent (like an external core)."""

    def __init__(self, require=True):
        self.require = require

    def binding(self, preset, processing_host):
        return {"key": preset["id"], "label": "Stub core", "requiresConsent": self.require}


class _StubPresets:
    def __init__(self, cards):
        self.cards = cards
        self.assigned = next(iter(cards))

    def assignments(self):
        return {"conversation": self.assigned}

    def get(self, key):
        return self.cards[key]


class ConsentLibrary(FakeLibrary):
    """A library that reports an active mind matching SCOPE."""

    def personal_ai(self):
        return {"id": SCOPE, "name": "Ninereeds"}


class CardConsentTest(unittest.TestCase):
    """The per-card memory-consent GET/POST round-trip."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.library = ConsentLibrary(self.root)
        self.presets = _StubPresets({CARD: {"id": CARD, "name": "Chatty",
                                            "runtimeId": CARD, "provider": "openai-compatible"}})
        self.conversations = Conversations(self.library, self.root)
        self.addCleanup(self.conversations.close)
        self.models = _StubModels(require=True)
        self.processing = MemoryProcessing(self.conversations, self.presets, self.models)
        self.conversations.memory_processing = self.processing
        revision = self.processing.settings(SCOPE)["revision"]
        self.processing.configure(SCOPE, {
            "enabled": True, "writerPresetId": CARD, "reviewEnabled": False,
            "reviewerPresetId": None, "processingHost": None,
            "revision": revision, "approvals": {},
        })
        self.service = SimpleChat(self.root, self.library, self.presets, None,
                                  conversations=self.conversations)

    def test_get_reports_pending_consent_then_allow_grants_it(self):
        state = self.service.memory_consent(SCOPE, CARD)
        self.assertTrue(state["enabled"])
        self.assertTrue(state["requiresConsent"])
        self.assertFalse(state["approved"])
        self.assertIsNone(state["choice"])
        self.assertEqual(state["key"], CARD)

        # Nothing remembered yet, so no stored choice.
        self.assertIsNone(self.service.memory_consent(SCOPE, CARD)["choice"])

        granted = self.service.set_memory_consent(SCOPE, CARD, {"decision": "allow", "remember": True})
        self.assertTrue(granted["approved"])
        self.assertEqual(granted["choice"], "allow")
        self.assertEqual(granted["choiceKey"], CARD)
        # Approval is reflected in memory processing settings too.
        self.assertTrue(self.processing.settings(SCOPE)["roles"]["writer"]["approved"])

        # Round trip: a fresh GET still reports the remembered allow.
        again = self.service.memory_consent(SCOPE, CARD)
        self.assertEqual(again["choice"], "allow")
        self.assertTrue(again["approved"])

    def test_deny_is_remembered_and_cleared_on_ask(self):
        denied = self.service.set_memory_consent(SCOPE, CARD, {"decision": "deny", "remember": True})
        self.assertEqual(denied["choice"], "deny")
        self.assertEqual(self.service.memory_consent(SCOPE, CARD)["choice"], "deny")
        # decision null (Ask) clears the stored choice.
        cleared = self.service.set_memory_consent(SCOPE, CARD, {"decision": None})
        self.assertIsNone(cleared["choice"])

    def test_allow_without_remember_grants_but_does_not_store(self):
        state = self.service.set_memory_consent(SCOPE, CARD, {"decision": "allow", "remember": False})
        self.assertTrue(state["approved"])
        self.assertIsNone(state["choice"])
        self.assertIsNone(self.service.memory_consent(SCOPE, CARD)["choice"])

    def test_bad_input_rejected(self):
        with self.assertRaises(InputError):
            self.service.set_memory_consent(SCOPE, CARD, {"decision": "maybe", "remember": True})
        with self.assertRaises(InputError):
            self.service.set_memory_consent(SCOPE, CARD, {"decision": "allow", "remember": "yes"})
        with self.assertRaises(InputError):
            self.service.set_memory_consent(SCOPE, CARD, {"decision": "allow", "remember": True, "extra": 1})
        with self.assertRaises(InputError):
            self.service.set_memory_consent(SCOPE, "c" * 32, {"decision": "allow", "remember": True})


if __name__ == "__main__":
    unittest.main()
"""Tests for the plain card chat (simple_chat) bound to a core preset.

Run with PYTHONPATH=personal python3 -m pytest personal/tests -q
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from memories import InputError
from openai_provider import OpenAICompatible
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
            {"name": "Local", "baseUrl": self.provider.base_url, "apiKey": "sk-test"})["id"]
        self.card = {"id": CARD, "name": "Chatty", "endpoint": self.provider_id,
                     "model": MODEL, "cli": None, "runtimeId": self.provider_id,
                     "provider": "openai-compatible", "internet": False, "effort": None}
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

    def test_clear_empties_the_card(self):
        self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})
        self.service.clear(SCOPE, CARD)
        self.assertEqual(self.service.conversation(SCOPE, CARD)["turns"], [])

    def test_card_without_endpoint_is_rejected(self):
        self.service = SimpleChat(self.root, FakeLibrary(self.root),
                                  FakePresets({CARD: {**self.card, "endpoint": None}}), self.store)
        with self.assertRaises(InputError):
            self.service.turn(SCOPE, {"presetId": CARD, "question": "hi"})

    def test_internet_on_auto_searches_and_injects_context(self):
        # The card's internet flag (not a request field) drives the search.
        stub = StubSearchServer()
        self.addCleanup(stub.close)
        old = os.environ.get("CONTROL_ROOM_SEARXNG_URL")
        os.environ["CONTROL_ROOM_SEARXNG_URL"] = stub.base_url
        self.addCleanup(lambda: os.environ.__setitem__("CONTROL_ROOM_SEARXNG_URL", old)
                        if old is not None else os.environ.pop("CONTROL_ROOM_SEARXNG_URL", None))
        online = {**self.card, "internet": True}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: online}), self.store)
        result = service.turn(SCOPE, {"presetId": CARD, "question": "quantum reactor demo"})
        # The first context message is the injected web block, and sources ride along.
        body = self.provider.requests[-1][2]
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertIn("Web search results", body["messages"][0]["content"])
        self.assertIn(StubSearchServer.PAGE_TEXT, body["messages"][0]["content"])
        self.assertTrue(result["sources"])
        self.assertEqual(result["sources"][0]["url"], f"{stub.base_url}/page")

    def test_internet_off_skips_search(self):
        stub = StubSearchServer()
        self.addCleanup(stub.close)
        old = os.environ.get("CONTROL_ROOM_SEARXNG_URL")
        os.environ["CONTROL_ROOM_SEARXNG_URL"] = stub.base_url
        self.addCleanup(lambda: os.environ.__setitem__("CONTROL_ROOM_SEARXNG_URL", old)
                        if old is not None else os.environ.pop("CONTROL_ROOM_SEARXNG_URL", None))
        offline = {**self.card, "internet": False}
        service = SimpleChat(self.root, FakeLibrary(self.root), FakePresets({CARD: offline}), self.store)
        result = service.turn(SCOPE, {"presetId": CARD, "question": "quantum reactor demo"})
        body = self.provider.requests[-1][2]
        # Only the orientation system message; no web context, no sources.
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertNotIn("Web search results", body["messages"][0]["content"])
        self.assertEqual(result["sources"], [])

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

    def memories(self, scope, query="", *, limit=4):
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
        with sqlite3.connect(root / f"chat-{SCOPE}.sqlite3") as db:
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
        with sqlite3.connect(root / f"chat-{SCOPE}.sqlite3") as db:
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


if __name__ == "__main__":
    unittest.main()
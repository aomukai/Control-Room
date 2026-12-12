"""Read-only memory tools shared by native agents and plan chat."""

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import sqlite3
import threading

from assistant_provider import memory_excerpts
from memories import clean_text


def _tool(name, description, field):
    return {
        "name": name, "description": description,
        "inputSchema": {
            "type": "object", "properties": {field: {"type": "string"}},
            "required": [field], "additionalProperties": False,
        },
    }


TOOLS = (
    _tool("recall", "Recall your own previous experiences, discoveries, decisions and conversations. "
          "Pass an empty query for recent memories; results are attributed historical evidence.", "query"),
    _tool("inspect_memory", "Examine a particular memory in greater detail, using an ID from recall.", "id"),
)


class RecallTools:
    responses_tools = [
        {"type": "function", "name": tool["name"], "description": tool["description"],
         "parameters": tool["inputSchema"], "strict": True}
        for tool in TOOLS
    ]

    def __init__(self, library, scope, on_recall, *, permitted=None, recent=None):
        self.recent = recent
        self.library = library
        self.scope = scope
        self.on_recall = on_recall
        self.permitted = permitted

    def call(self, name, arguments):
        if self.permitted is not None and not self.permitted():
            raise ValueError("Memory access has been turned off.")
        if not isinstance(arguments, dict):
            raise ValueError("Invalid memory tool arguments.")
        if name == "recall" and set(arguments) == {"query"}:
            query = arguments["query"]
            if query != "":
                query = clean_text(query, label="Search query", max_bytes=1024)
            matches = self.recent() if self.recent and not query else self.library.memories(self.scope, query, limit=4)
            self.on_recall([row["id"] for row in matches])
            return {"memories": memory_excerpts(matches)}
        if name == "inspect_memory" and set(arguments) == {"id"}:
            key = clean_text(arguments["id"], label="Memory ID", max_bytes=128)
            item = self.library.inspect(self.scope, key)
            self.on_recall([item["id"]])
            return {"memory": item}
        raise ValueError("Unknown memory tool or invalid arguments.")


# A native session may keep its tool catalogue across turns. Each process receives
# a fresh loopback capability, usable only while this turn is running.
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_REQUEST = 16 * 1024


class _MCPHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_args):
        pass  # The path is a private turn capability.

    def reply(self, status, payload=None):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(405)

    def do_POST(self):
        # Native clients send no browser origin. Browser pages have no access.
        address = "127.0.0.1:" + str(self.server.server_port)
        if (self.headers.get_all("Host") != [address] or self.headers.get_all("Origin")
                or not hmac.compare_digest(self.path.encode("utf-8"), self.server.capability)):
            self.reply(403)
            return
        lengths = self.headers.get_all("Content-Length") or []
        if (self.headers.get_content_type() != "application/json" or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 5
                or not 0 < int(lengths[0]) <= MAX_REQUEST or self.headers.get("Transfer-Encoding")):
            self.reply(400)
            return
        try:
            msg = json.loads(self.rfile.read(int(lengths[0])))
        except (ValueError, RecursionError):
            self.reply(400)
            return
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            self.reply(400)
            return
        if "id" not in msg:
            self.reply(202)
            return
        base = {"jsonrpc": "2.0", "id": msg["id"]}
        method = msg["method"]
        params = msg.get("params", {})
        if not isinstance(params, dict):
            self.reply(200, {**base, "error": {"code": -32602, "message": "Invalid parameters."}})
            return
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}}, "serverInfo": {"name": "mind-memory", "version": "1"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                value = self.server.tools.call(params.get("name"), params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            except (ValueError, KeyError, RuntimeError, OSError, sqlite3.Error):
                result = {"content": [{"type": "text", "text": "The requested memory lookup was unavailable."}],
                          "isError": True}
        else:
            self.reply(200, {**base, "error": {"code": -32601, "message": "Method unavailable."}})
            return
        self.reply(200, {**base, "result": result})


class TurnRecallServer:
    def __init__(self, tools):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _MCPHandler)
        self._server.tools = tools
        path = "/" + secrets.token_urlsafe(32)
        self._server.capability = path.encode("ascii")
        self.url = f"http://127.0.0.1:{self._server.server_port}{path}"
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()

    def close(self):
        if self._thread.is_alive():
            self._server.shutdown()
            self._thread.join()
        self._server.server_close()

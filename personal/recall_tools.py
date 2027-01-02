"""Read-only memory tools and an optional native turn handoff capability."""

from contextlib import nullcontext
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import secrets
import sqlite3
import threading
from typing import Any, Callable, Optional, cast

from assistant_provider import memory_excerpts
from hooks import env_count
from memories import clean_text

# How many memories one recall tool call returns; the excerpt shape carries the
# truncation markers, so an over-long result is reported, never clipped silently.
RECALL_PLAN_LIMIT = env_count("CONTROL_ROOM_RECALL_PLAN_LIMIT", 4)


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

    def __init__(self, library, scope, on_recall, *, recent=None, lookup=nullcontext, attribution=None):
        self.lookup = lookup
        self.recent = recent
        self.library = library
        self.scope = scope
        self.on_recall = on_recall
        self.attribution = attribution

    def call(self, name, arguments):
        if not isinstance(arguments, dict):
            raise ValueError("Invalid memory tool arguments.")
        if name == "recall" and set(arguments) == {"query"}:
            query = arguments["query"]
            if query != "":
                query = clean_text(query, label="Search query", max_bytes=1024)
            with self.lookup():
                matches = (self.recent() if self.recent and not query
                           else self.library.memories(self.scope, query, limit=RECALL_PLAN_LIMIT,
                                                      attribution=self.attribution))
            self.on_recall([row["id"] for row in matches], name)
            return {"memories": memory_excerpts(matches)}
        if name == "inspect_memory" and set(arguments) == {"id"}:
            key = clean_text(arguments["id"], label="Memory ID", max_bytes=128)
            with self.lookup():
                item = self.library.inspect(self.scope, key, attribution=self.attribution)
            message = item.get('message')
            if message:
                # The complete message already contains the requested fragment.
                item = {k: v for k, v in item.items() if k != 'text'}
            self.on_recall([part['id'] for part in message['parts']] if message else [item['id']], name)
            return {"memory": item}
        raise ValueError("Unknown memory tool or invalid arguments.")


# A native session may keep its tool catalogue across turns. Each process receives
# a fresh loopback capability, usable only while this turn is running.
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_REQUEST = 16 * 1024
RIPCORD_LIMIT = 32768
RIPCORD_FIELDS = ("objective", "verified", "outstanding", "next_action", "blockers")
RIPCORD_REQUIRED = ("objective", "verified", "next_action")
RIPCORD_TOOL = {
    "name": "ripcord",
    "description": "Submit a concise IDE handoff for this turn (32768 UTF-8 bytes total).",
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": RIPCORD_REQUIRED,
        "properties": {**{key: {"type": "string", "minLength": int(key in RIPCORD_REQUIRED)}
                           for key in RIPCORD_FIELDS},
                       "ask_user": {"type": "string", "minLength": 1, "description":
                                    "Actual questions to display before pausing for the user's reply."},
                       "continuation": {"type": "string", "enum": ["resume", "wait"]}},
    },
}


def _handoff(arguments):
    if not isinstance(arguments, dict) or set(arguments).difference(RIPCORD_FIELDS, {"ask_user", "continuation"}):
        raise ValueError("Invalid handoff fields.")
    fields = {key: arguments.get(key, "") for key in RIPCORD_FIELDS}
    for key in ("ask_user", "continuation"):
        if key in arguments:
            fields[key] = arguments[key]
    if (not all(isinstance(value, str) for value in fields.values())
            or any(not fields[key].strip() for key in RIPCORD_REQUIRED)
            or sum(len(value.encode("utf-8")) for value in fields.values()) > RIPCORD_LIMIT):
        raise ValueError("Invalid or oversized handoff.")
    mode = fields.get("continuation")
    if (mode not in (None, "wait", "resume") or ("ask_user" in fields and not fields["ask_user"].strip())
            or (mode == "wait" and not fields.get("ask_user")) or (mode == "resume" and "ask_user" in fields)):
        raise ValueError("To wait, supply the actual questions in ask_user. Do not combine with resume.")
    return {key: value.strip() for key, value in fields.items()}


class _TurnHTTPServer(ThreadingHTTPServer):
    tools: Optional[RecallTools]
    ripcord: Optional[Callable[[dict], str]]
    context_status: Optional[Callable[[], dict]]
    time_left: Optional[Callable[[], dict]]
    skills: Optional[Any]
    capability: bytes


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
        server = cast(_TurnHTTPServer, self.server)
        # Native clients send no browser origin. Browser pages have no access.
        address = "127.0.0.1:" + str(server.server_port)
        if (self.headers.get_all("Host") != [address] or self.headers.get_all("Origin")
                or not hmac.compare_digest(self.path.encode("utf-8"), server.capability)):
            self.reply(403)
            return
        lengths = self.headers.get_all("Content-Length") or []
        # Allow JSON escaping and the RPC envelope only on handoff-enabled turns.
        limit = MAX_REQUEST if server.ripcord is None else 6 * RIPCORD_LIMIT + MAX_REQUEST
        if (self.headers.get_content_type() != "application/json" or len(lengths) != 1
                or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > len(str(limit))
                or not 0 < int(lengths[0]) <= limit or self.headers.get("Transfer-Encoding")):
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
            catalogue = TOOLS if server.tools is not None else ()
            if server.ripcord is not None:
                catalogue += (RIPCORD_TOOL,)
            if server.restart is not None:
                catalogue += ({**RIPCORD_TOOL, "name": "restart_control_room",
                               "description": "Checkpoint and restart Control Room, then resume here. "
                                              "Warn the user first. Requires continuation=resume."},)
            if server.context_status is not None:
                catalogue += ({"name": "context_status", "description":
                               "Read latest context usage, sample age and room before safety. No handoff.",
                               "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},)
            if server.time_left is not None:
                catalogue += ({"name": "time_left", "description":
                               "Read time remaining in this turn before the runtime limit. No handoff.",
                               "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},)
            if server.skills is not None:
                catalogue += ({"name": "read_skill", "description": server.skills.tool_description(),
                               "inputSchema": {"type": "object",
                                               "properties": {"name": {"type": "string", "minLength": 1}},
                                               "required": ["name"], "additionalProperties": False}},)
            result = {"tools": catalogue}
        elif method == "tools/call":
            restarting = params.get("name") == "restart_control_room"
            handoff = restarting or params.get("name") == "ripcord"
            skill_call = params.get("name") == "read_skill"
            try:
                arguments = params.get("arguments", {})
                if params.get("name") == "context_status":
                    if arguments != {} or server.context_status is None:
                        raise ValueError("Context status unavailable.")
                    text = json.dumps(server.context_status())
                elif params.get("name") == "time_left":
                    if arguments != {} or server.time_left is None:
                        raise ValueError("Time remaining unavailable.")
                    text = json.dumps(server.time_left())
                elif skill_call and server.skills is not None:
                    if not isinstance(arguments, dict) or set(arguments) != {"name"}:
                        raise ValueError("A skill name is required.")
                    text = json.dumps(server.skills.read(arguments["name"]), ensure_ascii=False)
                elif restarting:
                    if server.restart is None:
                        raise ValueError("Service restart unavailable.")
                    text = server.restart(_handoff(arguments))
                elif handoff and server.ripcord is not None:
                    text = server.ripcord(_handoff(arguments))
                elif not handoff and server.tools is not None:
                    text = json.dumps(server.tools.call(params.get("name"), arguments), ensure_ascii=False)
                else:
                    raise ValueError("Tool unavailable.")
                result = {"content": [{"type": "text", "text": text}]}
            except (ValueError, KeyError, RuntimeError, OSError, sqlite3.Error) as error:
                if handoff:
                    # The precise cause, not a generic refusal: the caller has to
                    # tell an ineligible turn from an unreachable tool.
                    message = ("Ripcord is unavailable for this turn." if server.ripcord is None
                               else f"Handoff rejected: {error}")
                else:
                    # Exception messages and arguments may contain private text.
                    if not skill_call:
                        logging.getLogger(__name__).warning(
                            "Turn memory lookup failed (%s)", type(error).__name__)
                    message = ("The requested skill was unavailable." if skill_call else
                               "The requested memory lookup was unavailable.")
                result = {"content": [{"type": "text", "text": message}],
                          "isError": True}
        else:
            self.reply(200, {**base, "error": {"code": -32601, "message": "Method unavailable."}})
            return
        self.reply(200, {**base, "result": result})


class TurnRecallServer:
    def __init__(self, tools, *, ripcord=None, restart=None, context_status=None, time_left=None, skills=None):
        self._server = _TurnHTTPServer(("127.0.0.1", 0), _MCPHandler)
        self._server.tools = tools
        self._server.restart = restart
        self._server.ripcord = ripcord
        self._server.context_status = context_status
        self._server.time_left = time_left
        self._server.skills = skills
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

"""Loopback HTTP host for the personal Control Room."""

import argparse
import base64
import errno
import hmac
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import notifications
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import traceback
import uuid
import workshops
from urllib.parse import parse_qs, unquote, urlsplit

from assistant_provider import _split_inline_images
import cleanup
from memories import InputError, Library, ReadOnlyError, checked_path, clean_text, MAX_MESSAGE_BYTES
import storage_cutover
from pairing import CHALLENGE, COOKIE_LIFETIME, OPERATOR_ERROR, Pairing

PUBLIC = Path(__file__).resolve().parent / "public"
ORIGINAL_PUBLIC = PUBLIC / "original"
ORIGINAL_ASSETS = PUBLIC / "original"
ORIGINAL_MEDIA = re.compile(r"(?:assets/icons/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+\.svg|audio/[a-zA-Z0-9_-]+\.mp3)")
MONACO = PUBLIC.parents[1] / "node_modules/monaco-editor/min/vs"
MONACO_PREFIX = "/vendor/monaco/vs/"
SCOPE_ROUTE = re.compile(r"/api/mycelia/([^/]+)(?:/|$)")
PRESET_ROUTE = re.compile(r"/api/core-presets(?:/([a-f0-9]{32}))?")
# The execution contract a trusted registry's client probes: which registry ids
# this host will resolve a turn's core from.
CORE_REGISTRY_ROUTE = "/api/core-registry"
ASSIGNMENT_ROUTE = re.compile(r"/api/core-assignments(?:/(conversation|coding))?")
DELEGATION_ROUTE = re.compile(r"/api/core-presets/([a-f0-9]{32})/delegations")
# Sealing is voluntary and reversible: PUT here freezes every field but the name,
# and PUT .../unseal clears the seal so the card is editable again.
SEAL_ROUTE = re.compile(r"/api/core-presets/([a-f0-9]{32})/seal")
UNSEAL_ROUTE = re.compile(r"/api/core-presets/([a-f0-9]{32})/unseal")
# The residency API of the local model pool a card's endpoint points at: POST
# asks the pool to make the card's model resident (and never waits for the load),
# GET only reports. A card whose endpoint is not a local pool is reported
# unsupported, so selecting any other core is unaffected.
POOL_ROUTE = re.compile(r"/api/core-presets/([a-f0-9]{32})/pool")
MEMORY_ROUTE = re.compile(r"/api/mycelia/([a-f0-9]{32})/memories")
PROCESSING_ROUTE = re.compile(r"/api/mycelia/([a-f0-9]{32})/memory-settings(?:/(preview|retry))?")
OPENAI_ROUTE = re.compile(r"/api/openai-providers(?:/([a-f0-9]{32}))?")
PROVIDER_TEMPLATE_ROUTE = re.compile(r"/api/provider-templates(?:/([a-f0-9]{32}))?")
EXPLORE_ROUTE = re.compile(r"/api/mycelia/([a-f0-9]{32})/memories/([^/]{1,2048})")
WORKSPACE_ROUTE = re.compile(r"/api/workspaces/([a-zA-Z0-9_-]{1,128})/(files|file|search)")
NATIVE_ROUTE = re.compile(
    r"/api/mycelia/([a-f0-9]{32})/native/(start|history|([a-zA-Z0-9_-]{1,128})/(events|decide|cancel|steer|rollover|ripcord|restart|answer|grant))"
)
# The durable, ordered lifecycle log of one mind (see Conversations.lifecycle):
# GET a page of checkpoint/continuation/steering facts, oldest first by default.
LIFECYCLE_ROUTE = re.compile(r"/api/mycelia/([a-f0-9]{32})/lifecycle-events")
# Everything one mind currently has in flight: live runtime sessions and durable
# decisions and checkpoints, independent of the IDE's workspace.
ACTIVE_TASKS_ROUTE = re.compile(r"/api/mycelia/([a-f0-9]{32})/active-tasks")
# Plain OpenAI-compatible chat bound to a core card (endpoint + model). POST a
# turn to the collection; GET history by preset and optional conversation id.
SIMPLE_CHAT_ROUTE = re.compile(
    r"/api/mycelia/([a-f0-9]{32})/simple-chat(?:/([a-f0-9]{32}))?(?:/(memory-consent))?"
)
# The bridge to Mercury's settings API: two routes, reached through the same
# loopback tool proxy Mercury already runs, authenticated by the browser session
# cookie this host forwards verbatim.
MERCURY_SETTINGS_ROUTE = re.compile(r"/api/mercury-settings/(cores|select|bridges)")
# Optional applications register themselves here with a credential of their own;
# the registration persists while availability reports expire (app_registry.py).
APPS_ROUTE = re.compile(r"/api/apps(?:/([a-z0-9][a-z0-9._-]{0,63}))?(?:/(availability|capabilities))?$")
# The operator's enrolment plane: which exact application ids may register at
# all, and with which fixed roles (app_registry.py); session-only by design.
ENROLLMENTS_ROUTE = re.compile(r"/api/enrollments(?:/([a-z0-9][a-z0-9._-]{0,63}))?$")
# Hygieia's health-check alerts arrive here and leave through Mercury; the durable
# queue, fixed templates and bounded retry live in notification_routing.py.
NOTIFICATIONS_ROUTE = re.compile(r"/api/notifications(?:(/events)|/([a-z0-9][a-z0-9._-]{0,63})/ack)?$")

# Centralised backup administration binds registered applications to store
# scopes; the operator session only (backup_targets.py, BACKUP_TARGETS.md).
TARGETS_ROUTE = re.compile(r"/api/targets(?:/([a-z0-9][a-z0-9._-]{0,63}))?(?:/(operations))?$")
# The Agentic (local) core a personal-dashboard IDE turn runs on: the core
# fields a tab may still send, which the host deliberately ignores for one.
AGENTIC_CORE_ROUTE = "/api/agentic-core"
IDE_CORE_FIELDS = ("runtimeId", "provider", "model", "effort", "presetId")
# In personal-dashboard mode the main Control Room owns everything that defines
# a mind's execution, so this host refuses these writes (their reads stay open).
DASHBOARD_WRITES = (
    ("POST", re.compile(r"/api/personal-ai")),
    ("POST", re.compile(r"/api/minds(?:/(?:switch|restore|delete))?")),
    ("POST", re.compile(r"/api/core-presets")),
    ("PUT", re.compile(r"/api/core-presets/[a-f0-9]{32}")),
    ("DELETE", re.compile(r"/api/core-presets/[a-f0-9]{32}")),
    ("PUT", re.compile(r"/api/core-presets/[a-f0-9]{32}/delegations")),
    ("PUT", re.compile(r"/api/core-presets/[a-f0-9]{32}/seal")),
    ("PUT", re.compile(r"/api/core-presets/[a-f0-9]{32}/unseal")),
    ("POST", re.compile(r"/api/openai-providers(?:/.*)?")),
    ("PUT", re.compile(r"/api/openai-providers(?:/.*)?")),
    ("DELETE", re.compile(r"/api/openai-providers(?:/.*)?")),
    ("POST", re.compile(r"/api/provider-templates")),
    ("DELETE", re.compile(r"/api/provider-templates/[a-f0-9]{32}")),
    ("POST", re.compile(r"/api/storage/(?:root|discover)")),
    ("POST", re.compile(r"/api/storage/(?:backups|restore|migrate|prune|preview|checkpoint)")),
    ("POST", re.compile(r"/api/storage/(?:quicksave|quickload|autosave)")),
    ("POST", re.compile(r"/api/storage/(?:adopt|cutover)")),
    ("DELETE", re.compile(r"/api/storage/runtime")),
)
DASHBOARD_WRITE_ERROR = "This is a personal dashboard. Manage cores and providers in Control Room."
MAX_BODY = 8 * 1024 * 1024
PAIR_PAGE = b"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pair this browser with Control Room</title>
<style>
  :root { color-scheme: light dark; font-family: system-ui, sans-serif; }
  main { max-width: 35rem; margin: 12vh auto; padding: 1.25rem; line-height: 1.55; }
  code { white-space: normal; overflow-wrap: anywhere; }
</style>
<main>
  <h1>Pair this browser</h1>
  <p>On this computer, run <code>./service.py open</code> from the Control Room folder.</p>
  <p>If you started Control Room in a terminal, run <code>./run.sh --print-launch-url</code>
     with the same port and data directory, then open the printed link.</p>
  <p>Once paired, you can bookmark this local address.</p>
</main>
</html>
"""


def restart_for_checkpoint(server, session):
    """Only the installed host can enqueue a restart, after durable publication."""
    if storage_cutover.unit_name() != "control-room":
        raise ValueError("Restart requires the Control Room user service.")
    scope = session.mycelium
    with server.agents.lock:
        pending = server.conversations.pending_continuations(scope)
        if [row["turnId"] for row in pending] != [session.id]:
            raise ValueError("Expected exactly one recoverable checkpoint.")
        live = server.agents.active_sessions(scope)
        if any(not item.get("durableHelper") for item in live) or server.simple_chat._live:
            raise ValueError("Another turn is active.")
        surviving = [item["turnId"] for item in live]
        with server.conversations.db(scope) as db:
            if db.execute("""SELECT 1 FROM turns WHERE state='running'
                    AND id NOT IN (SELECT value FROM json_each(?)) LIMIT 1""",
                    (json.dumps(surviving),)).fetchone():
                raise ValueError("Another turn is active.")
        result = subprocess.run(["systemctl", "--user", "--no-block", "restart", "control-room.service"],
                                capture_output=True, timeout=10)
        if result.returncode:
            raise RuntimeError("The service manager declined the restart.")


def workspace_names(workspaces):
    """Granted workspaces' display names keyed by id, for a whole feed at once.

    The registry is the live ``Workspaces`` instance, whose ``list`` reports
    ``{"id", "name"}`` rows. An id a turn still records but the registry no
    longer grants simply has no name: the feed names it None and the reason is
    the stale turn, not a wrong lookup."""
    if workspaces is None:
        return {}
    return {row["id"]: row["name"] for row in workspaces.list()}


def active_task_feed(scope, agents, conversations, workspaces):
    """One mind's Active Tasks feed: every turn in a non-terminal state.

    The durable half (pending decisions, pending continuations) always exists;
    the live half exists only while a runtime session holds the turn, which is
    exactly when its approval requests are answerable. A recorded delegation has
    no live half and never enters this feed: the runtime reported its status once,
    when the parent turn committed, and nothing revises that report.
    The two are merged by turn id and ordered by last activity, newest first.
    Nothing here depends on the IDE's current workspace."""
    entries = {entry["turnId"]: entry for entry in conversations.active_turns(scope)}
    live = [session for session in (agents.active_sessions(scope) if agents is not None else [])
            if session["mycelium"] == scope]
    live_ids = {session["turnId"] for session in live}
    # A live turn's durable row is usually still running, so the feed's own
    # durable filter skips it: read those turns directly to keep their question.
    unknown = [session["turnId"] for session in live if session["turnId"] not in entries]
    for entry in conversations.turn_entries(scope, unknown):
        entries[entry["turnId"]] = entry
    for session in live:
        entry = entries.get(session["turnId"])
        if entry is None:
            # No durable row at all: the live session is the only source.
            entry = {"id": session["turnId"], "turnId": session["turnId"],
                     "conversationId": session["conversationId"], "title": "",
                     "question": "", "workspaceId": session["workspaceId"],
                     "workspaceName": None, "presetId": None, "runtimeId": None,
                     "core": None, "origin": session["origin"], "states": [],
                     "created": session["created"], "updated": session["created"]}
            entries[session["turnId"]] = entry
        if session["origin"] == "mercury":
            entry["origin"] = "mercury"
        if session["workspaceId"]:
            entry["workspaceId"] = session["workspaceId"]
        updated = entry["updated"] or entry["created"]
        if session["created"] and session["created"] > updated:
            updated = session["created"]
        entry["updated"] = updated
        entry["states"] = (["approval"] if session["approvals"] else
                           entry["states"] or ["running"])
    names = workspace_names(workspaces)
    tasks = []
    for entry in entries.values():
        entry["workspaceName"] = names.get(entry.get("workspaceId"))
        # Whether a runtime session holds this turn right now, and the pending
        # decision's own id: the reader needs both to tell an answerable pause
        # from a durable one left behind by a restart (see orphan_decision).
        entry["live"] = entry["turnId"] in live_ids
        entry.setdefault("decisionId", None)
        tasks.append(entry)
    tasks.sort(key=lambda entry: entry["updated"] or "", reverse=True)
    return {"count": len(tasks), "tasks": tasks}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def log_request(self, code="-", size="-"):
        # Request targets can include a pairing secret or personal information.
        method = self.command if self.command in {"GET", "POST", "PUT", "DELETE"} else "HTTP"
        self.log_message("%s %s", method, code)

    def log_error(self, *_args):
        self.log_message("HTTP request rejected")

    def respond(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "media-src 'self' data:; worker-src 'self' blob:; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(data)

    def json(self, status, payload):
        self.respond(
            status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def body(self, required=(), optional=()):
        if len(self.headers.get_all("Content-Type", [])) != 1:
            raise InputError("Send one application/json Content-Type header.")
        if self.headers.get_content_type() != "application/json":
            raise InputError("Send an application/json request.")
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1:
            raise InputError("Send one Content-Length header and a JSON body.")
        length = lengths[0]
        if not re.fullmatch(r"[0-9]{1,7}", length) or not 0 < int(length) <= MAX_BODY:
            raise InputError("Invalid request body length.")

        def object_pairs(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise InputError("JSON field names must be unique.")
            return result

        def invalid_constant(_):
            raise InputError("Invalid JSON number.")

        try:
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise InputError("Incomplete JSON body.")
            data = json.loads(
                raw.decode("utf-8"), object_pairs_hook=object_pairs, parse_constant=invalid_constant
            )
        except InputError:
            raise
        except (ValueError, RecursionError) as error:
            raise InputError("Invalid JSON body.") from error
        if not isinstance(data, dict) or not set(required) <= data.keys() <= set(required + optional):
            raise InputError("The JSON object has missing or unexpected fields.")
        return data

    def query(self, target, key, default=""):
        try:
            params = parse_qs(target.query, keep_blank_values=True, errors="strict", max_num_fields=1)
        except (UnicodeError, ValueError) as error:
            raise InputError("Invalid query string.") from error
        if params.keys() - {key}:
            raise InputError(f"Use {key} for this request.")
        value = params.get(key, [default])[0]
        if len(value.encode("utf-8")) > 4096:
            raise InputError("The query may contain at most 4096 UTF-8 bytes.")
        return value

    def queries(self, target, allowed):
        """Parse a query string into at most the named keys, each at most once,
        each at most 4096 UTF-8 bytes; any other key is refused."""
        names = set(allowed)
        try:
            params = parse_qs(target.query, keep_blank_values=True, errors="strict",
                              max_num_fields=len(names))
        except (UnicodeError, ValueError) as error:
            raise InputError("Invalid query string.") from error
        if params.keys() - names:
            raise InputError("Unsupported query parameter.")
        for key, values in params.items():
            if len(values) != 1:
                raise InputError(f"Use {key} at most once for this request.")
            if len(values[0].encode("utf-8")) > 4096:
                raise InputError("The query may contain at most 4096 UTF-8 bytes.")
        return {key: values[0] for key, values in params.items()}

    def authenticated(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        pairing = self.server.pairing
        value = cookie.get(pairing.cookie_name)
        return value is not None and hmac.compare_digest(
            value.value.encode("utf-8"), pairing.session.encode("ascii")
        )

    def launch(self, path):
        pairing = self.server.pairing
        purpose = self.headers.get("Sec-Purpose", self.headers.get("Purpose", "")).partition(";")[0]
        if purpose.strip() == "prefetch":
            self.respond(204, b"", "text/plain")
            return
        if not pairing.redeem(path.removeprefix("/open/")):
            self.respond(404, PAIR_PAGE, "text/html; charset=utf-8")
            return
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header(
            "Set-Cookie", f"{pairing.cookie_name}={pairing.session}; Path=/; "
            f"HttpOnly; SameSite=Strict; Max-Age={COOKIE_LIFETIME}"
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def asset(self, path):
        path = unquote(path)
        if path.startswith(MONACO_PREFIX):
            base, relative = MONACO, path.removeprefix(MONACO_PREFIX)
        elif path.startswith("/original/"):
            base, relative = ORIGINAL_PUBLIC, path.removeprefix("/original/")
            if relative != "styles.css" and not ORIGINAL_MEDIA.fullmatch(relative):
                raise KeyError(path)
            if relative.startswith("assets/icons/") and not (base / relative).is_file():
                base, relative = ORIGINAL_ASSETS, relative.removeprefix("assets/")
        else:
            base, relative = PUBLIC, path.removeprefix("/")
        try:
            target = checked_path(base / (relative or "index.html"))
        except (OSError, ValueError):
            raise KeyError(path) from None
        if base not in target.parents or not target.is_file():
            raise KeyError(path)
        if any(part.startswith(".") for part in target.relative_to(base).parts):
            raise KeyError(path)
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.respond(200, target.read_bytes(), content_type)

    def workspace(self, match, target):
        instance_id, operation = match.groups()
        service = self.server.workspaces
        if operation == "search" and self.command == "GET":
            self.json(200, {"files": service.search(instance_id, self.query(target, "q"))})
            return
        path = self.query(target, "path")
        if operation == "files" and self.command == "GET":
            self.json(200, {"files": service.files(instance_id, path)})
        elif operation == "file" and self.command == "GET":
            self.json(200, service.read(instance_id, path))
        elif operation == "file" and self.command == "PUT":
            data = self.body(("text", "revision"))
            self.json(200, service.save(instance_id, path, data["text"], data["revision"]))
        elif operation == "file" and self.command == "POST":
            self.json(201, service.create(instance_id, path, self.body(("text",))["text"]))
        else:
            raise KeyError(target.path)

    def dreaming(self, path):
        scheduler = getattr(self.server, "dream_scheduler")
        work = getattr(self.server, "dream_work")
        if self.command == "POST":
            try:
                if path == "/api/dreaming/run":
                    self.body()
                    scheduler.request_run()
                else:
                    settings = self.body(tuple(scheduler.settings()))
                    if settings.get('semantic') is True:
                        work.resolve(settings.get('cardId'))
                    scheduler.configure(settings)
            except (ValueError, KeyError) as error:
                if isinstance(error, InputError):
                    raise
                raise InputError("Check the dreaming schedule and selected card.") from None
        elif path != "/api/dreaming" or self.command != "GET":
            raise KeyError(path)
        self.json(200, dict(settings=scheduler.settings(), status=scheduler.status(), cards=work.cards()))

    def dashboard_write(self, path):
        """Whether this request is a write the personal dashboard refuses."""
        if not getattr(self.server, "personal_dashboard", False):
            return False
        return any(method == self.command and pattern.fullmatch(path)
                   for method, pattern in DASHBOARD_WRITES)

    def storage_payload(self, payload):
        """Attach the live backup schedule to a storage response (contract §5.3).

        `service` is the systemd user unit this host runs under, so the Settings
        section can say whether a relocation can restart the host by itself; it
        is null in a foreground session, which must not promise a restart."""
        scheduler = getattr(self.server, "backup_scheduler", None)
        return {**payload, "schedule": scheduler.status() if scheduler else None,
                "service": storage_cutover.unit_name(),
                "readOnly": bool(getattr(self.server, "personal_dashboard", False))}

    def storage_summary(self):
        """Versioned, allowlisted Mercury view. Never return journals or recovery paths."""
        if getattr(self.server, "personal_dashboard", False):
            raise RuntimeError("Connect to the authoritative Control Room host for storage status.")
        data = self.server.library.storage_status()
        policy = data["backups"]["policy"]
        minds = []
        for mind in data["backups"]["minds"]:
            pending = [r["operation"] for r in data["journal"]
                       if r["mind"] == mind["id"] and r["state"] != "done"]
            minds.append({key: mind[key] for key in
                          ("id", "name", "active", "available", "lastBackup", "verified", "lastAttempt")} |
                         {"recoveryRequired": pending, "destinationAvailable": not mind["destinationError"],
                          "unavailableArchives": sum(not a["available"] for a in mind["archives"])})
        return dict(version=1, settingsUrl=f"http://{self.server.expected_host}/#storage-settings",
                    myceliumRoot=data["roots"]["mycelium"], volumeAvailable=data["volume"]["ok"],
                    backup={k: policy[k] for k in ("root", "external", "available", "verified",
                                                  "intervalHours", "retention")},
                    automaticScheduling=False, pruning=False, minds=minds)

    def workshop_state(self):
        """The active mind's workshop directory, and the note its bootstrap carries.

        Control Room owns the location, so a consumer (Mercury) reads it here
        rather than keeping its own copy. The directory and its ``HOUSEHOLD.md``
        log are created on demand; the note is returned with the path so both
        surfaces tell the agent the same thing."""
        mind = self.server.library.personal_ai()
        if mind is None:
            return {"version": 1, "workshop": None, "mind": None, "instruction": None}
        path = workshops.ensure(mind["name"])
        return {"version": 1, "workshop": str(path),
                "mind": {"id": mind["id"], "name": mind["name"]},
                "instruction": workshops.instruction(path)}

    DISCOVER_DEADLINE = 5.0

    def discover_storage(self, library, path, *, verify=False):
        """Run the bounded storage preview off the request thread (S1).

        The scan holds the storage read barrier, so it may wait behind a writer;
        the request thread waits at most `DISCOVER_DEADLINE` seconds and reports
        `incomplete` with the explicit limits when the deadline passes. The
        worker keeps winding down in the background rather than stalling the
        response."""
        box = {}

        def worker():
            try:
                box["report"] = library.discover_report(path, verify=verify)
            except BaseException as error:  # Delivered on the request thread.
                box["error"] = error

        thread = threading.Thread(target=worker, name="storage-discover", daemon=True)
        thread.start()
        thread.join(self.DISCOVER_DEADLINE)
        if thread.is_alive():
            return {"candidates": [], "incomplete": True, "verify": verify,
                    "deadlineSeconds": self.DISCOVER_DEADLINE, "limits": library.discover_limits()}
        error = box.get("error")
        if error is not None:
            raise error
        report = box.get("report")
        if report is None:
            return {"candidates": [], "incomplete": True, "verify": verify,
                    "deadlineSeconds": self.DISCOVER_DEADLINE, "limits": library.discover_limits()}
        return report

    def runtime_scope(self):
        """(live, resumable, blocked): the state behind the runtime-file panel.

        Live sessions come from the agent registry; the durable half (a running
        turn, a saved checkpoint, a pending decision) is read from every
        registered mind's chat store. ``blocked`` is set when one of those
        stores exists but cannot be read, which retains every item rather than
        offering to delete one that may still be in use (contract §8.3)."""
        from conversations import runtime_state
        library = self.server.library
        live = set()
        active = library.personal_ai()
        if active is not None:
            live.update(session["conversationId"]
                        for session in self.server.agents.active_sessions(active["id"]))
        running, owed, blocked = runtime_state(library)
        return live | running, owed, blocked

    def runtime_payload(self):
        """The managed runtime-file inventory (contract §8.3)."""
        live, resumable, blocked = self.runtime_scope()
        return {"items": cleanup.runtime_inventory(
            self.server.library.root, live=live, resumable=resumable,
            blocked=blocked or "Runtime deletion is suspended pending safety checks.")}

    def mercury_settings(self, action):
        """Bridge to Mercury's settings API through its loopback tool proxy.

        The host presents its own verified operator session: ``dispatch`` has
        already authenticated this ``/api/`` request against the very cookie
        Mercury checks, and the loopback cookie jar is shared by every Control
        Room port, so a browser paired with several hosts sends more than one
        ``control_room_session_<port>`` cookie. Naming this host and its own
        session — rather than trusting whichever cookie the browser listed
        first — is what Mercury's pairing-HMAC check requires."""
        import mercury_settings
        pairing = self.server.pairing
        cookie = f"{pairing.cookie_name}={pairing.session}"
        url = mercury_settings.base_url()
        try:
            if action == "bridges":
                if not getattr(self.server, "personal_dashboard", False) or self.command not in ("GET", "POST"):
                    raise KeyError(action)
                data = self.body(("action",), ("platform", "settings")) if self.command == "POST" else None
                status, payload = mercury_settings._request(
                    url, self.command, "/settings/bridges", cookie, pairing.host, data)
            elif action == "cores":
                status, payload = mercury_settings.cores(url, cookie, pairing.host)
            else:
                data = self.body(("scope", "coreId"))
                status, payload = mercury_settings.select(url, cookie, pairing.host,
                                                          data["scope"], data["coreId"])
        except (OSError, HTTPException) as error:
            self.json(502, {"error": f"Mercury settings are unavailable: {error}"})
            return
        self.json(status, payload)

    # ---- Agentic (Mercury local) core ----------------------------------------

    def agentic_cores(self):
        """Mercury's core directory, over the same loopback bridge the dashboard uses.

        Unreachable or refused Mercury is a RuntimeError: the dashboard route
        answers 502 and a turn is refused — this host never substitutes another
        core for the one the operator selected."""
        import mercury_settings
        pairing = self.server.pairing
        cookie = f"{pairing.cookie_name}={pairing.session}"
        try:
            status, payload = mercury_settings.cores(mercury_settings.base_url(), cookie, pairing.host)
        except (OSError, HTTPException) as error:
            raise RuntimeError(f"Mercury settings are unavailable: {error}") from None
        if status != 200:
            message = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(message, dict):
                message = message.get("message") or message.get("type")
            raise RuntimeError(message or f"Mercury settings answered HTTP {status}.")
        return payload

    def agentic_core_state(self, payload=None):
        """Mercury's selected local (Agentic) core, resolved as this host would run it.

        The selection is Mercury's; the definition is the trusted registry's, so a
        core that no longer exists, changed or cannot be bound on this host is
        reported unavailable rather than silently replaced."""
        payload = self.agentic_cores() if payload is None else payload
        data = (payload.get("scopes") or {}).get("local") or {}
        selected = data.get("selected_id")
        if not selected:
            return {"state": "unset", "core": None,
                    "reason": "No agentic core is selected. Choose one in Control Room settings."}
        excluded = next((row.get("reason") for row in data.get("excluded") or ()
                         if row.get("id") == selected), None)
        card = next((row for row in data.get("cards") or () if row.get("id") == selected), None)
        if card is None:
            return {"state": "unavailable", "core": None,
                    "reason": excluded or "The selected agentic core is not available on this host."}
        try:
            resolved = self.server.core_registry.resolve(selected)
        except InputError as error:
            return {"state": "unavailable", "core": None, "reason": str(error)}
        return {"state": "ready", "core": resolved, "reason": None}

    def agentic_preset(self):
        """The core a new personal-dashboard IDE turn must run on, or a clear refusal."""
        state = self.agentic_core_state()
        if state["state"] != "ready":
            raise InputError(state["reason"])
        return state["core"]

    def agentic_reference(self, data, reference):
        """The core a personal-dashboard IDE turn runs on, and the body to use.

        Mercury owns the dashboard's Agentic core, so an IDE turn that names no
        registry core and continues no checkpoint runs on Mercury's current
        selection, whatever core fields the tab still sent. Unset or unavailable
        is refused here; there is no fallback to a CLI default."""
        if (reference is not None or data.get("workspaceId") is None
                or data.get("resumeFrom") is not None):
            return reference, data
        resolved = self.agentic_preset()
        return resolved, {key: value for key, value in data.items() if key not in IDE_CORE_FIELDS}

    def pool_residency(self, preset_id, *, preload):
        """The local model pool behind one core card's endpoint, if there is one.

        POST starts the card's model loading and returns at once — the pool's
        load budget is minutes long, so the caller polls this route instead of
        holding the request open (GET only reports). A card whose endpoint is not
        a loopback pool, or no longer resolves, is reported unsupported.
        """
        from model_pool import pool_preload, pool_status
        try:
            card = self.server.presets.get(preset_id)
            base_url = self.server.openai_providers.get(card.get("endpoint"))["baseUrl"]
        except (KeyError, TypeError, InputError):
            return {"supported": False}
        status = (pool_preload(base_url, card.get("model"), budget=0)
                  if preload else pool_status(base_url))
        if not isinstance(status, dict):
            return {"supported": False}
        return {"supported": True, "status": status}

    def configuration(self, path):
        residency = POOL_ROUTE.fullmatch(path)
        if residency:
            # Before the dashboard write guard: a personal dashboard still needs
            # to preload the local model its cards run on.
            if self.command not in ("GET", "POST"):
                raise KeyError(path)
            self.json(200, self.pool_residency(residency[1], preload=self.command == "POST"))
            return True
        if getattr(self.server, "personal_dashboard", False) and self.dashboard_write(path):
            self.json(403, {"error": DASHBOARD_WRITE_ERROR})
            return True
        if path == AGENTIC_CORE_ROUTE:
            # Personal-dashboard only: Mercury owns the core definitions, so the
            # host publishes the one core it would run rather than a catalog.
            if self.command != "GET" or not getattr(self.server, "personal_dashboard", False):
                raise KeyError(path)
            try:
                state = self.agentic_core_state()
            except RuntimeError as error:
                self.json(502, {"error": str(error)})
            else:
                self.json(200, state)
            return True
        if path == "/api/host-mode":
            if self.command != "GET":
                raise KeyError(path)
            mode = "personal" if getattr(self.server, "personal_dashboard", False) else "standard"
            self.json(200, {"mode": mode})
            return True
        if path == "/api/version":
            # The capability advertisement a trusted registry's client reads before
            # it will select and execute an effort-configured card here. The shape
            # is deliberately minimal: capabilityVersion names the contract, and
            # effort.policy is the one feature this host must prove to run a card
            # that pins a reasoning effort (see reasoning_effort).
            if self.command != "GET":
                raise KeyError(path)
            self.json(200, {"capabilities": {"capabilityVersion": 1, "effort": {"policy": 1},
                                              "chat": {"codex": 1}}})
            return True
        if path == CORE_REGISTRY_ROUTE:
            # The execution contract a trusted registry probes before it selects
            # one of its cores here: the registry ids this host will resolve from.
            if self.command != "GET":
                raise KeyError(path)
            self.json(200, self.server.core_registry.status())
            return True
        library = self.server.library
        if path == "/api/personal-ai":
            if self.command == "GET":
                mind = library.personal_ai()
                self.json(200, {"mind": mind, "existing": [] if mind else library.legacy_candidates()})
            elif self.command == "POST":
                data = self.body(("name",), ("sourceId",))
                if "sourceId" not in data and library.legacy_candidates():
                    raise InputError("Choose the saved memories to use, or choose to start with empty memory.")
                mind = library.start_personal_ai(data["name"], source_id=data.get("sourceId"))
                self.json(201, mind)
            elif self.command == "PUT":
                data = self.body(("name",))
                self.json(200, {"mind": library.rename_personal_ai(data["name"])})
            else:
                raise KeyError(path)
            return True
        if path == "/api/minds":
            if self.command == "GET":
                self.json(200, {"minds": library.minds()})
            elif self.command == "POST":
                data = self.body(("name",))
                self.json(201, library.add_mind(data["name"]))
            else:
                raise KeyError(path)
            return True
        if path == "/api/minds/switch":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("id",))
            anomalies = library.scan_anomalies()
            if anomalies:
                self.json(409, {
                    "error": "Resolve leftover memory stores before switching minds.",
                    "anomalies": anomalies,
                })
                return True
            self.json(200, {"mind": library.switch_mind(data["id"])})
            return True
        if path == "/api/minds/restore":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("id", "name"))
            self.json(201, library.restore_mind(data["id"], data["name"]))
            return True
        if path == "/api/minds/delete":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("id",), optional=("path",))
            self.json(200, library.delete_anomaly(data["id"], data.get("path")))
            return True
        if path == "/api/workshop":
            if self.command != "GET":
                raise KeyError(path)
            self.json(200, self.workshop_state())
            return True
        if path == "/api/storage/summary":
            if self.command != "GET":
                raise KeyError(path)
            self.json(200, self.storage_summary())
            return True
        if path == "/api/storage/discover":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(optional=("path", "verify"))
            verify = data.get("verify", False)
            if not isinstance(verify, bool):
                raise InputError("verify must be true or false.")
            self.json(200, self.discover_storage(library, data.get("path"), verify=verify))
            return True
        if path == "/api/storage":
            if self.command != "GET":
                raise KeyError(path)
            self.json(200, self.storage_payload(library.storage_status()))
            return True
        if path == "/api/storage/operation":
            if self.command != "GET":
                raise KeyError(path)
            self.json(200, library.storage_operation())
            return True
        if path == "/api/storage/root":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("path",), ("dryRun",))
            self.json(200, library.set_mycelium_root(data["path"], dry_run=bool(data.get("dryRun"))))
            return True
        if path == "/api/storage/adopt":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("path",), ("scopes", "confirm"))
            if data.get("confirm") is True:
                self.json(200, library.adopt_mycelium_root(
                    data["path"], scopes=data.get("scopes"), confirm=True))
            else:
                self.json(200, library.preview_adoption(data["path"]))
            return True
        if path == "/api/storage/cutover":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("target",), ("scope", "scopes", "service", "timeout", "migrate"))
            scopes = data.get("scopes")
            if scopes is None and data.get("scope") is not None:
                scopes = [data["scope"]]
            self.json(200, library.launch_cutover(
                data["target"], scopes=scopes, migrate=bool(data.get("migrate")),
                service=data.get("service"), timeout=data.get("timeout")))
            return True
        if path == "/api/storage/backups":
            if self.command == "GET":
                self.json(200, self.storage_payload(library.backup_status()))
                return True
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(optional=("root", "intervalHours", "retention", "action", "mind"))
            action = data.get("action")
            if action is None:
                self.json(200, library.set_backup_policy(
                    root=data.get("root"), interval_hours=data.get("intervalHours"),
                    retention=data.get("retention")))
            elif action == "backup":
                scope = data.get("mind")
                if scope is None:
                    self.json(200, {"backups": library.backup_all(kind="manual")})
                else:
                    self.json(200, library.backup_mind(scope, kind="manual"))
            else:
                raise InputError("Unknown backup action.")
            return True
        if path == "/api/storage/restore":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("mind", "archive", "confirm"), ("digest",))
            if data["confirm"] is not True:
                raise InputError("Confirm the restore before it replaces the mind's memory store.")
            self.json(200, library.restore_backup(
                data["mind"], data["archive"], confirm=True, digest=data.get("digest")))
            return True
        if path == "/api/storage/quicksave":
            if self.command == "GET":
                params = self.queries(urlsplit(self.path), ("mind",))
                self.json(200, library.quicksave_status(params.get("mind") or None))
                return True
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(optional=("mind",))
            self.json(200, library.quicksave_mind(data.get("mind") or None))
            return True
        if path == "/api/storage/quickload":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("confirm",), ("mind",))
            if data["confirm"] is not True:
                raise InputError("Confirm the quickload before it replaces the mind's memory store.")
            scope = data.get("mind") or None
            if scope is None:
                active = library.personal_ai()
                scope = active["id"] if active else None
            agents = self.server.agents
            live = [session for session in (agents.active_sessions(scope) if agents is not None and scope else [])
                    if session.get("mycelium") == scope]
            if live:
                raise InputError("A turn is still active in this workspace.")
            self.json(200, library.quickload_mind(data.get("mind") or None, confirm=True))
            return True
        if path == "/api/storage/prune":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(optional=("mind", "confirm"))
            if data.get("confirm") is not True:
                raise InputError("Confirm pruning before archives are removed.")
            scope = data.get("mind")
            if scope is None:
                active = library.personal_ai()
                scope = active["id"] if active else None
            if scope is None:
                raise InputError("Name the mind to prune, or bind an active mind.")
            self.json(200, library.prune_backups(scope, confirm=True))
            return True
        if path == "/api/storage/preview":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("mind", "archive"), ("digest",))
            self.json(200, library.preview_restore(data["mind"], data["archive"],
                                                  digest=data.get("digest")))
            return True
        if path == "/api/storage/checkpoint":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(optional=("mind", "name"))
            scope = data.get("mind")
            if scope is None:
                active = library.personal_ai()
                scope = active["id"] if active else None
            self.json(200, library.checkpoint_mind(scope, name=data.get("name")))
            return True
        if path == "/api/storage/autosave":
            scheduler = getattr(self.server, "autosave_scheduler", None)
            if self.command == "GET":
                self.json(200, {"policy": library.autosave_policy(),
                                "schedule": scheduler.status() if scheduler else None})
                return True
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(optional=("enabled", "intervalHours", "retentionCount",
                                       "retentionAgeHours", "retentionBytes", "action"))
            changes = {}
            for key, name in (("enabled", "enabled"), ("intervalHours", "interval_hours"),
                              ("retentionCount", "retention_count"),
                              ("retentionAgeHours", "retention_age_hours"),
                              ("retentionBytes", "retention_bytes")):
                if key in data:
                    changes[name] = data[key]
            policy = library.set_autosave_policy(**changes) if changes else library.autosave_policy()
            action = data.get("action")
            if action is None:
                self.json(200, policy)
                return True
            if action != "run":
                raise InputError("Unknown autosave action.")
            if scheduler is None or not scheduler.request_run():
                raise InputError("No autosave scheduler on this host.")
            self.json(200, policy)
            return True
        if path == "/api/storage/migrate":
            if self.command != "POST":
                raise KeyError(path)
            data = self.body(("mind",), ("dryRun", "confirm"))
            if data.get("dryRun"):
                self.json(200, library.migration_plan(data["mind"]))
            elif data.get("confirm") is True:
                self.json(200, library.migrate_mind(data["mind"], confirm=True))
            else:
                raise InputError("Confirm the migration before it moves the mind's memory store.")
            return True
        if path == "/api/storage/runtime":
            if self.command == "GET":
                self.json(200, self.runtime_payload())
                return True
            if self.command != "DELETE":
                raise KeyError(path)
            data = self.body(optional=("ids", "confirm"))
            if data.get("confirm") is not True:
                raise InputError("Confirm the runtime files to delete.")
            ids = data.get("ids")
            if (not isinstance(ids, list) or not ids
                    or not all(isinstance(item, str) and item for item in ids)):
                raise InputError("Name the runtime items to delete.")
            live, resumable, blocked = self.runtime_scope()
            if blocked:
                raise InputError(blocked)
            self.json(200, {"removed": cleanup.delete_runtime_items(
                library.root, ids, live=live, resumable=resumable)})
            return True
        presets = self.server.presets
        processing = PROCESSING_ROUTE.fullmatch(path)
        if processing:
            scope, action = processing.groups()
            worker = self.server.conversations.memory_processing
            fields = ("enabled", "writerPresetId", "reviewEnabled", "reviewerPresetId", "processingHost", "revision")
            try:
                if self.command == "GET" and action is None:
                    result = worker.settings(scope)
                elif self.command == "POST" and action == "preview":
                    result = worker.preview(scope, self.body(optional=fields))
                elif self.command == "POST" and action == "retry":
                    result = worker.retry(scope, turn_id=self.body(optional=("turnId",)).get("turnId"))
                elif self.command == "PUT" and action is None:
                    result = worker.configure(scope, self.body(fields, ("approvals",)))
                else:
                    raise KeyError(path)
            except ValueError as error:
                raise InputError(str(error)) from error
            self.json(200, result)
            return True
        delegation = DELEGATION_ROUTE.fullmatch(path)
        if delegation:
            from core_presets import DELEGATION_ROLES
            key = delegation[1]
            if self.command == "GET":
                self.json(200, {"delegations": presets.delegations(key), "roles": list(DELEGATION_ROLES)})
            elif self.command == "PUT":
                data = self.body(("bindings",))
                if not isinstance(data["bindings"], dict):
                    raise InputError("Provide delegation bindings by role.")
                self.json(200, {"delegations": presets.set_delegations(key, data["bindings"]),
                                "roles": list(DELEGATION_ROLES)})
            else:
                raise KeyError(path)
            return True
        seal = SEAL_ROUTE.fullmatch(path)
        if seal:
            if self.command != "PUT":
                raise KeyError(path)
            self.json(200, presets.seal(seal[1]))
            return True
        unseal = UNSEAL_ROUTE.fullmatch(path)
        if unseal:
            if self.command != "PUT":
                raise KeyError(path)
            self.json(200, presets.unseal(unseal[1]))
            return True
        preset = PRESET_ROUTE.fullmatch(path)
        if preset:
            key = preset[1]
            if self.command == "GET" and key is None:
                cards = presets.list()
                if getattr(self.server, "personal_dashboard", False):
                    # A personal dashboard shows only the registry-owned cards it
                    # defers to. Legacy personal cards stay in the store — their
                    # rows, conversations and bindings are untouched — but are
                    # not offered in any selector.
                    cards = [card for card in cards if card.get("registry")]
                from reasoning_effort import POLICY
                self.json(200, {"presets": cards, "effortPolicy": POLICY})
            elif self.command == "GET":
                self.json(200, presets.lookup(key))
            elif self.command == "POST" and key is None:
                self.json(201, presets.create(self.body(
                    ("name",),
                    ("endpoint", "model", "cli", "internet", "parentId", "contextWindow", "maxTokens", "effort"),
                )))
            elif self.command == "PUT" and key is not None:
                data = self.body((), ("name", "contextWindow", "maxTokens", "endpoint", "model",
                                      "cli", "internet", "parentId", "effort"))
                self.json(200, presets.configure(key, data))
            elif self.command == "DELETE" and key is not None:
                self.json(200, presets.archive(key))
            else:
                raise KeyError(path)
            return True
        assignment = ASSIGNMENT_ROUTE.fullmatch(path)
        if assignment:
            if self.command == "GET" and assignment[1] is None:
                choices = presets.assignments()
            elif self.command == "PUT" and assignment[1] is not None:
                choices = presets.assign(assignment[1], self.body(("presetId",))["presetId"])
            else:
                raise KeyError(path)
            self.json(200, {"assignments": choices})
            return True
        if path == "/api/openai-providers/discover" and self.command == "POST":
            data = self.body(("baseUrl",), ("apiKey", "allowInsecure"))
            models = self.server.openai_providers.preview_models(
                data["baseUrl"], data.get("apiKey"), allow_insecure=bool(data.get("allowInsecure")))
            self.json(200, {"models": models})
            return True
        catalog = re.fullmatch(r"/api/openai-providers/([a-f0-9]{32})/models", path)
        if catalog and self.command == "GET":
            self.json(200, {"models": self.server.openai_providers.discover_models(
                catalog[1], self.server.presets.models_for_endpoint(catalog[1]))})
            return True
        providers = OPENAI_ROUTE.fullmatch(path)
        if providers:
            store = self.server.openai_providers
            key = providers[1]
            if self.command == "GET" and key is None:
                status = store.status()
                for item in status["providers"]:
                    item["chatModels"] = self.server.presets.models_for_endpoint(item["id"])
                self.json(200, status)
            elif self.command == "POST" and key is None:
                self.json(201, store.configure(self.body(("name", "baseUrl"), ("apiKey", "models", "vision", "allowInsecure"))))
            elif self.command == "PUT" and key is not None:
                self.json(200, store.configure({**self.body(("name", "baseUrl"), ("apiKey", "models", "vision", "allowInsecure")), "id": key}))
            elif self.command == "DELETE" and key is not None:
                self.json(200, store.remove(key))
            else:
                raise KeyError(path)
            return True
        templates = PROVIDER_TEMPLATE_ROUTE.fullmatch(path)
        if templates:
            store = self.server.provider_templates  # pyright: ignore[reportAttributeAccessIssue]
            key = templates[1]
            if self.command == "GET" and key is None:
                self.json(200, store.status())
            elif self.command == "POST" and key is None:
                self.json(201, store.create(self.body(("name", "baseUrl"))))
            elif self.command == "DELETE" and key is not None:
                self.json(200, store.remove(key))
            else:
                raise KeyError(path)
            return True
        return False

    def _memory_destination(self, route, card_id):
        runtime = clean_text(route.get("runtimeId"), label="Runtime", max_bytes=64)
        provider = route.get("provider", "configured")
        if provider not in ("configured", "chatgpt-plan", "openai-compatible"):
            raise InputError("Choose an available provider.")
        from acp_runtime import omp_card
        if card_id and provider == "chatgpt-plan":
            return ("openai", "OpenAI")
        if card_id and omp_card(route):
            agent = self.server.agents.card_runtime(route, required=False)
            destination = agent.memory_destination("configured")
        elif provider == "openai-compatible":
            try:
                destination = ("openai-compatible", self.server.openai_providers.label(runtime))
            except InputError:
                raise InputError("Choose a configured OpenAI-compatible provider.") from None
        else:
            try:
                destination = self.server.agents.memory_destination(runtime, provider)
            except ValueError as error:
                raise InputError(str(error)) from error
        return destination

    def _memory_notice_detail(self, route, card_id):
        """Display-only endpoint and model for the memory notice, never a key."""
        model = route.get("model") if isinstance(route.get("model"), str) else None
        endpoint = None
        from acp_runtime import omp_card
        try:
            if card_id and omp_card(route):
                endpoint = self.server.agents.card_runtime(route, required=False).config.get("endpoint")
            elif route.get("provider", "configured") == "openai-compatible":
                endpoint = self.server.openai_providers.agent_snapshot(route.get("runtimeId"))[0].get("baseUrl")
        except (InputError, ValueError, KeyError, AttributeError):
            endpoint = None
        return (endpoint or None), model

    def memory_access(self, action):
        access = self.server.library.memory_access
        if action == "forget":
            card = self.server.presets.get(self.body(("presetId",))["presetId"])
            access.forget(card["id"])
            self.json(200, {})
            return
        if action not in ("check", "mute"):
            raise KeyError(action)
        data = self.body(("presetId",) if action == "mute" else (), ("presetId", "runtimeId", "provider"))
        card_id = data.get("presetId")
        route = self.server.presets.get(card_id) if card_id is not None else data
        destination = self._memory_destination(route, card_id)
        endpoint, model = self._memory_notice_detail(route, card_id)
        if destination is None:
            self.json(200, {"local": True, "label": None, "endpoint": None, "model": model,
                            "destination": None, "muted": False})
            return
        key, label = destination
        if action == "mute":
            if card_id is None:
                raise InputError("Save a core card to stop reminding you about it.")
            access.remember(card_id, key)
        self.json(200, {"local": False, "label": label, "endpoint": endpoint, "model": model,
                        "destination": key, "muted": access.muted(card_id, key)})

    def core_reference(self, data):
        """The registry core a turn names, resolved and verified where it lives.

        A turn that carries none of the contract's three fields is an ordinary
        personal turn and has no registry core. A turn that names one gets the
        card read from that trusted registry — never from the snapshot it
        submitted — with its selected digest and snapshot checked against the
        registry's current definition, so a card that changed, an archived card
        and an untrusted registry all fail here rather than starting a turn."""
        if not any(field in data for field in ("coreRegistry", "coreDigest", "coreSnapshot")):
            return None
        registry = data.get("coreRegistry")
        if not isinstance(registry, str) or not registry.strip():
            raise InputError("Name the registry this core was selected from.")
        preset_id = data.get("presetId")
        if not isinstance(preset_id, str):
            raise InputError("Choose a saved core card to run.")
        return self.server.core_registry.resolve(
            preset_id, registry=registry, digest=data.get("coreDigest"), snapshot=data.get("coreSnapshot"))

    def native_configuration(self, scope, data, preset=None):
        identity = self.server.library.identity(scope)
        if "identityId" in data and data["identityId"] != (identity and identity["id"]):
            raise InputError("The mind for this turn has changed. Reload the app before continuing.")
        # A registry core was already resolved from its registry (see
        # core_reference); anything else is looked up in the personal store,
        # which reads through to the trusted registries as well.
        if preset is None and data.get("presetId") is not None:
            preset = self.server.presets.get(data["presetId"])
        if preset is not None and any(field in data and data[field] != preset[field]
                                      for field in ("runtimeId", "provider", "model", "effort")):
            raise InputError("The selected core preset has changed. Select it again.")
        route = preset if preset is not None else data
        runtime = clean_text(route.get("runtimeId", "codex"), label="Runtime ID", max_bytes=64)
        provider, model, effort = route.get("provider", "configured"), route.get("model"), route.get("effort")
        # A plain workspace turn selects its card explicitly. A conversation is
        # scopeless (no granted workspace yet) but still names its card preset,
        # so an OpenAI-compatible card resolves to its own ACP runtime there too
        # instead of falling through to the CLI's configured provider.
        if preset and (data.get("workspaceId") or (data.get("profile") == "conversation"
                                                   and provider == "openai-compatible")):
            if runtime == "chatgpt-plan" and preset.get("cli") == "codex" and model and provider == "chatgpt-plan":
                runtime = "codex"
                preset = {**preset, "runtimeId": runtime}
            elif runtime == "chatgpt-plan-omp" and provider == "chatgpt-plan":
                agent = getattr(self.server, "agents").card_runtime(preset)
                return agent._runtime_id, dict(provider=provider, model=model, effort=effort, identity=identity,
                                               core_preset=preset)
            elif provider == "openai-compatible":
                agent = self.server.agents.card_runtime(preset)
                # The card resolved to its own isolated OMP runtime, which reads
                # its endpoint, model and reasoning effort from the generated
                # profile. It is not the CLI's configured provider, so the legacy
                # provider/model/effort guard below does not apply to it.
                return agent._runtime_id, dict(provider="configured", model=None, effort=effort,
                                               identity=identity, core_preset=preset)
        if runtime == "chatgpt-plan":
            raise InputError("Use Workbench plan chat for this core preset.")
        if runtime != "codex" and (provider != "configured" or model is not None or effort is not None):
            raise InputError("This CLI uses the provider and model in its own configuration.")
        return runtime, dict(provider=provider, model=model, effort=effort, identity=identity, core_preset=preset)

    def lifecycle(self, match, target):
        mycelium_id = match[1]
        self.server.library.require_personal(mycelium_id)
        if self.command != "GET":
            raise KeyError(target.path)
        params = self.queries(target, ("conversation", "turn", "after", "since", "limit", "order"))
        after, limit = params.get("after"), params.get("limit")
        # Parse only digits, and bound the digits, before touching int().
        if after is not None and not re.fullmatch(r"[0-9]{1,18}", after):
            raise InputError("Invalid lifecycle cursor.")
        if limit is not None and not re.fullmatch(r"[0-9]{1,4}", limit):
            raise InputError("Invalid lifecycle limit.")
        conversation, turn = params.get("conversation"), params.get("turn")
        for name, value in (("conversation", conversation), ("turn", turn)):
            if value is not None and not re.fullmatch(r"[a-f0-9]{32}", value):
                raise InputError(f"Invalid lifecycle {name}.")
        order = params.get("order", "asc")
        if order not in ("asc", "desc"):
            raise InputError("Invalid lifecycle order.")
        self.json(200, self.server.conversations.lifecycle(
            mycelium_id, conversation=conversation, turn=turn,
            after=int(after) if after is not None else None, since=params.get("since"),
            limit=int(limit) if limit is not None else 100, order=order))

    def active_tasks(self, match, target):
        mycelium_id = match[1]
        self.server.library.require_personal(mycelium_id)
        if self.command != "GET":
            raise KeyError(target.path)
        try:
            agents = self.server.agents
        except AttributeError:
            agents = None
        self.json(200, active_task_feed(
            mycelium_id, agents, self.server.conversations,
            getattr(self.server, "workspaces", None)))

    def native(self, match, target):
        mycelium_id, action, session_id, operation = match.groups()
        self.server.library.require_personal(mycelium_id)
        if action in ("history", "start") and self.command == "POST":
            options = ("runtimeId", "provider", "model", "effort", "presetId", "identityId",
                       "coreRegistry", "coreDigest", "coreSnapshot")
            if action == "history":
                data = self.body(("workspaceId",), options)
            else:
                data = self.body(("workspaceId", "question"), options + ("conversationId", "editorContext",
                                                                        "rollover", "resumeFrom", "continuationOwner",
                                                                        "profile", "recallIds"))
            workspace_id = data["workspaceId"]
            if workspace_id is not None:
                workspace_id = clean_text(workspace_id, label="Workspace ID", max_bytes=128)
            workspace_path = self.server.workspaces.root(workspace_id) if workspace_id is not None else None
            reference = self.core_reference(data)
            if action == "start" and getattr(self.server, "personal_dashboard", False):
                # Mercury owns the Agentic core the IDE runs on; the tab has no
                # IDE core selector to name one from.
                reference, data = self.agentic_reference(data, reference)
            runtime_id, config = self.native_configuration(mycelium_id, data, reference)
            if action == "history":
                chats = self.server.agents.history(runtime_id, mycelium_id, workspace_id, workspace_path, **config)
                self.json(200, {"conversations": chats})
                return
            question = clean_text(data["question"], label="Question", max_bytes=MAX_MESSAGE_BYTES, strip=False)
            conversation_id = data.get("conversationId")
            if conversation_id is not None:
                conversation_id = clean_text(conversation_id, label="Conversation ID", max_bytes=128)
            editor_context = None
            if "editorContext" in data:
                from workspaces import parts
                attachment = data["editorContext"]
                if (workspace_id is None or not isinstance(attachment, dict)
                        or set(attachment) != {"kind", "path", "text"}
                        or attachment["kind"] not in ("file", "selection")):
                    raise InputError("Choose a file or selection in the granted IDE workspace.")
                parts(attachment["path"])
                clean_text(attachment["text"], label="Editor context", max_bytes=12 * 1024, strip=False)
                editor_context = "User-attached editor context (quoted source):\n" + json.dumps(attachment, ensure_ascii=False)
            _preset = config.get("core_preset") or {}
            memories = [] if config["identity"] else self.server.library.memories(
                mycelium_id, _split_inline_images(question)[0], limit=4,
                attribution={"turn_id": None,  # assigned by agents.start below; not yet known here
                             "workspace": workspace_id,
                             "task_or_session_id": conversation_id,
                             "core_card_revision": self.server.library.card_revision(
                                 _preset["id"], _preset.get("sealedAt")) if _preset.get("id") else None})
            # The host resolves the profile and validates the caller's per-turn
            # recall selection, so the runtime never infers either from the
            # request. Only an explicit conversation is named: a card chat
            # sends neither field and keeps its published behaviour.
            if data.get("profile") not in (None, "conversation"):
                raise InputError("A turn may only be narrowed to a conversation.")
            recall_ids = data.get("recallIds")
            if recall_ids is not None and (
                    not isinstance(recall_ids, list) or len(recall_ids) > 16
                    or not all(isinstance(item, str) and re.fullmatch(r"[a-f0-9]{32}", item)
                               for item in recall_ids)):
                raise InputError("Recall ids name at most 16 memory IDs.")
            if recall_ids is not None and data.get("profile") != "conversation":
                # The runtime refuses a recall selection outside a conversation;
                # the host refuses it here so the caller gets the boundary's 400
                # rather than a generic 500 from a request it just validated.
                raise InputError("Recall ids are only valid for a conversation.")
            config = {**config, "profile": data.get("profile"), "recall_ids": recall_ids}
            # Who manages this turn's continuation: the host, or a caller (e.g.
            # Mercury) that starts it itself. Defaults to the host. Only a turn
            # that asks for a checkpoint has a continuation to own, so the owner
            # is refused without one instead of being silently ignored.
            if "continuationOwner" in data and data["continuationOwner"] not in ("host", "caller"):
                raise InputError("Invalid continuation owner.")
            if "rollover" in data or "resumeFrom" in data:
                config = {**config, "rollover": data.get("rollover", False), "resume_from": data.get("resumeFrom")}
                if "continuationOwner" in data:
                    config = {**config, "continuation_owner": data["continuationOwner"]}
            elif "continuationOwner" in data:
                raise InputError("Continuation ownership needs a rollover or resume request.")
            self.json(201, self.server.agents.start(runtime_id, mycelium_id, workspace_id, workspace_path, conversation_id,
                                         question, memories, editor_context=editor_context, **config))
            return
        if operation == "grant":
            # The execution grant is a property of one conversation, not of a
            # live turn, so it is resolved before the session lookup: a granted
            # workspace survives a restart and a rollover of that conversation,
            # and is never reachable by any other conversation.
            service = self.server.conversations
            if self.command == "GET":
                self.json(200, {"grant": service.grant(mycelium_id, session_id)})
                return
            if self.command == "POST":
                data = self.body(("workspaceId", "mode"))
                workspace_id = clean_text(data["workspaceId"], label="Workspace ID", max_bytes=128)
                if data["mode"] not in ("read", "write"):
                    raise InputError("Choose read or write for this grant.")
                try:
                    path = str(self.server.workspaces.root(workspace_id))
                except KeyError:
                    raise InputError("Choose a granted workspace.") from None
                self.json(200, {"grant": service.set_grant(mycelium_id, session_id, workspace_id,
                                                          path, data["mode"])})
                return
            if self.command == "DELETE":
                self.json(200, {"revoked": service.clear_grant(mycelium_id, session_id)})
                return
            raise KeyError(target.path)
        runtime = self.server.agents.owns(mycelium_id, session_id)
        if runtime is None:
            # No live session holds this turn: a checkpoint paused across a
            # restart has only its durable decision left, and that is resolved
            # here rather than mistaken for an unknown turn.
            self.orphan_decision(mycelium_id, session_id, operation)
            return
        if operation == "events" and self.command == "GET":
            after = self.query(target, "after", "0")
            if not re.fullmatch(r"[0-9]{1,12}", after):
                raise InputError("Invalid event cursor.")
            self.json(200, runtime.events(mycelium_id, session_id, int(after)))
        elif operation == "decide" and self.command == "POST":
            data = self.body(("requestId", "decision"), ("approval",))
            request_id = clean_text(data["requestId"], label="Request ID", max_bytes=128)
            if data["decision"] not in ("approve", "decline"):
                raise InputError("Decision must be approve or decline.")
            # ``approval`` defaults to "operator" for existing IDE and client
            # callers. "auto" is the persistent, operator-scoped YOLO window
            # (Mercury); the runtime refuses it for any request the host did not
            # mark auto-approvable, so a client cannot widen it here.
            approval = data.get("approval", "operator")
            if approval not in ("operator", "auto"):
                raise InputError("Approval source must be operator or auto.")
            self.json(200, runtime.decide(mycelium_id, session_id, request_id, data["decision"],
                                          approval=approval))
        elif operation == "cancel" and self.command == "POST":
            self.body()
            self.json(200, runtime.cancel(mycelium_id, session_id))
        elif operation == "restart" and self.command == "POST":
            self.body()
            self.json(200, runtime.request_ripcord(mycelium_id, session_id, restart=True))
        elif operation == "ripcord" and self.command == "POST":
            self.body()
            self.json(200, runtime.request_ripcord(mycelium_id, session_id))
        elif operation == "rollover" and self.command == "POST":
            data = self.body(("workspaceId",), ("resume",))
            resume = data.get("resume", False)
            if type(resume) is not bool:
                raise InputError("Invalid continuation request.")
            self.json(200, runtime.rollover_ready(mycelium_id, session_id, data["workspaceId"], resume=resume))
        elif operation == "steer" and self.command == "POST":
            data = self.body(("message",))
            self.json(200, runtime.steer(mycelium_id, session_id, data["message"]))
        elif operation == "answer" and self.command == "POST":
            data = self.body(("decisionId", "answer"))
            decision_id = clean_text(data["decisionId"], label="Decision ID", max_bytes=64)
            answer = clean_text(data["answer"], label="Answer", max_bytes=MAX_MESSAGE_BYTES, strip=False)
            self.json(200, runtime.answer_decision(mycelium_id, session_id, decision_id, answer))
        else:
            raise KeyError(target.path)

    def orphan_decision(self, mycelium_id, session_id, operation):
        """Resolve a paused checkpoint whose runtime session did not survive a
        restart.

        The durable decision stays visible and cancellable. Answering replays
        the continuation snapshot recorded with it through the registry, which
        re-resolves the runtime that started the turn; a decision recorded
        before snapshots existed stays visible but unanswerable."""
        service = self.server.conversations
        decision = service.decision(mycelium_id, session_id)
        if decision is None:
            raise ValueError("Unknown turn for this conversation.")
        if operation == "cancel" and self.command == "POST":
            if decision["state"] not in ("pending", "starting"):
                raise ValueError("Unknown turn for this conversation.")
            self.body()
            service.mark_decision_cancelled(
                mycelium_id, session_id, decision["id"],
                "Cancelled after the restart that left the decision without a runtime session.")
            self.json(200, {"status": "cancelled", "stopped": [], "continuation": None,
                            "decision": decision["id"]})
        elif operation == "answer" and self.command == "POST":
            data = self.body(("decisionId", "answer"))
            decision_id = clean_text(data["decisionId"], label="Decision ID", max_bytes=64)
            answer = clean_text(data["answer"], label="Answer", max_bytes=MAX_MESSAGE_BYTES, strip=False)
            self.json(200, self.server.agents.answer_decision(
                mycelium_id, session_id, decision_id, answer))
        else:
            raise ValueError("Unknown turn for this conversation.")

    def simple_chat(self, match, target):
        mycelium_id, preset_id, action = match.groups()
        service = self.server.simple_chat
        self.server.library.require_personal(mycelium_id)
        if action is not None:
            if preset_id is None:
                raise KeyError(target.path)
            if action == "memory-consent":
                if self.command == "GET":
                    self.json(200, service.memory_consent(mycelium_id, preset_id))
                    return
                if self.command == "POST":
                    self.json(200, service.set_memory_consent(
                        mycelium_id, preset_id, self.body(("decision",), ("remember",))))
                    return
            raise KeyError(target.path)
        if self.command == "GET" and preset_id is not None:
            result = (service.history(mycelium_id, preset_id, self.query(target, "conversationId") or None)
                      if target.query
                      else service.conversation(mycelium_id, preset_id))
            self.json(200, result)
            return
        if self.command == "DELETE" and preset_id is not None:
            # Old cached tabs used DELETE for New conversation. Do not erase their history.
            raise InputError("Refresh Control Room to start a new conversation without erasing this one.")
        if self.command == "POST" and preset_id is None:
            data = self.body(("presetId", "question"), ("conversationId", "conversationUid", "files", "remember",
                                                        "requestId", "coreRegistry", "coreDigest",
                                                        "coreSnapshot"))
            # The card is read through the same verified path as a native turn:
            # naming a registry core that changed, is archived or is untrusted
            # is refused here, before the turn is handed to the chat.
            self.core_reference(data)
            self.json(201, service.turn(mycelium_id, data))
            return
        raise KeyError(target.path)

    def attachment(self):
        data = self.body(("name", "mime", "data"), ("workspaceId",))
        name = clean_text(data["name"], label="Attachment name", max_bytes=200)
        name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip() or "attachment"
        mime = clean_text(data["mime"], label="Attachment type", max_bytes=120)
        raw = data["data"]
        if not isinstance(raw, str) or len(raw) > 5 * 1024 * 1024:
            raise InputError("Attachment data is too large.")
        try:
            blob = base64.b64decode(raw, validate=True)
        except ValueError as error:
            raise InputError("Attachment data is not valid base64.") from error
        if not blob or len(blob) > 3 * 1024 * 1024:
            raise InputError("Attachments may be at most 3 MiB.")
        workspace_id = data.get("workspaceId")
        base = self.server.library.root / "attachments"
        if workspace_id:
            workspace_id = clean_text(workspace_id, label="Workspace ID", max_bytes=128)
            try:
                base = self.server.workspaces.root(workspace_id) / ".control-room" / "attachments"
            except KeyError:
                raise InputError("Choose a granted workspace to attach files.") from None
        base.mkdir(parents=True, exist_ok=True)
        target = base / f"{uuid.uuid4().hex}-{name}"
        target.write_bytes(blob)
        self.json(201, {"name": name, "mime": mime, "size": len(blob), "path": str(target)})

    def dispatch(self):
        host = self.server.expected_host
        origins = self.headers.get_all("Origin", [])
        if self.headers.get_all("Host", []) != [host] or (
            origins and origins != [f"http://{host}"]
        ) or self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
            self.json(403, {"error": "Use the local address printed at startup."})
            return

        if not self.path.startswith("/") or self.path.startswith("//"):
            raise InputError("Invalid request target.")
        target = urlsplit(self.path)
        if self.command == "GET" and target.path == "/pairing-status":
            nonce = self.query(target, "nonce")
            if not CHALLENGE.fullmatch(nonce):
                raise KeyError(target.path)
            self.respond(200, self.server.pairing.sign("status", nonce).encode("ascii"), "text/plain")
            return
        if self.command == "GET" and target.path.startswith("/open/"):
            self.launch(target.path)
            return
        if self.command == "GET" and target.path in {"/", "/index.html"} and not self.authenticated():
            self.respond(200, PAIR_PAGE, "text/html; charset=utf-8")
            return
        apps = APPS_ROUTE.fullmatch(target.path)
        if apps:
            # Optional applications hold no browser session: app_registry
            # authenticates each request with the registered app's own credential.
            from app_registry import route as app_route
            app_route(self, apps, target)
            return
        enrollment_match = ENROLLMENTS_ROUTE.fullmatch(target.path)
        if enrollment_match:
            # Enrolments are the operator plane; enroll_route refuses app credentials.
            from app_registry import enroll_route as app_enroll_route
            app_enroll_route(self, enrollment_match)
            return
        notifications_match = NOTIFICATIONS_ROUTE.fullmatch(target.path)
        if notifications_match:
            # Health events carry the producing app's own credential and its notify
            # role; notification_routing refuses anything else (see NOTIFICATION_ROUTING.md).
            from notification_routing import route as notification_route
            notification_route(self, notifications_match)
            return
        targets_match = TARGETS_ROUTE.fullmatch(target.path)
        if targets_match:
            # Backup administration is the operator plane; route() re-checks the
            # session itself and refuses app credentials (see BACKUP_TARGETS.md).
            from backup_targets import route as target_route
            target_route(self, targets_match)
            return
        if target.path.startswith("/api/") and not self.authenticated():
            self.json(401, {"error": OPERATOR_ERROR})
            return
        if target.path.startswith("/api/"):
            if target.path in ("/api/dreaming", "/api/dreaming/run"):
                self.dreaming(target.path)
                return
            mercury = MERCURY_SETTINGS_ROUTE.fullmatch(target.path)
            if mercury:
                self.mercury_settings(mercury[1])
                return
            scheduler = getattr(self.server, 'dream_scheduler', None)
            if scheduler and self.command in ('POST','DELETE') and not target.path.endswith(('/history','/rollover')):
                scheduler.touch()
            scoped = SCOPE_ROUTE.match(target.path)
            if scoped:
                active = self.server.library.personal_ai()
                if not active or scoped[1] != active["id"]:
                    raise KeyError(target.path)
            if self.command == "POST" and target.path.startswith("/api/memory-access/"):
                self.memory_access(target.path.removeprefix("/api/memory-access/"))
                return
            try:
                if self.configuration(target.path):
                    return
            except (BrokenPipeError, ConnectionResetError):
                # A tab navigated away before the response finished.
                raise
            except (ValueError, OSError) as error:
                if target.path.startswith("/api/storage"):
                    raise InputError(str(error)) from error
                raise
            if target.path == "/api/folders" and self.command == "GET":
                from workspaces import browse
                self.json(200, browse(self.query(target, "path", "") or None))
                return
            if target.path == "/api/workspaces" and self.command in ("GET", "POST"):
                if self.command == "GET":
                    self.json(200, {"workspaces": self.server.workspaces.list()})
                else:
                    self.json(201, self.server.workspaces.add(self.body(("path",))["path"]))
                return
            if target.path == "/api/agent-settings" and self.command in ("GET", "POST"):
                from yolo import read_settings, write_settings
                root = self.server.library.root
                if self.command == "GET":
                    self.json(200, read_settings(root))
                else:
                    data = self.body((), ("yolo", "sandbox"))
                    if not data.keys() & {"sandbox", "yolo"} or any(type(v) is not bool for v in data.values()):
                        raise InputError("Send a boolean sandbox or auto-approval setting.")
                    try:
                        settings = write_settings(root, **data)
                    except ValueError as error:
                        raise InputError(str(error)) from error
                    self.json(200, settings)
                return
            progress = re.fullmatch(r"/api/simple-chat/activity/([a-f0-9-]{36})", target.path)
            if progress and self.command == "GET":
                active = self.server.library.personal_ai()
                if not active:
                    raise KeyError(target.path)
                self.json(200, self.server.simple_chat.activity(active["id"], progress[1]))
                return
            preview = re.fullmatch(r"/api/attachments/([a-f0-9]{24})/image", target.path)
            if preview and self.command == "GET":
                image, mime = self.server.workspaces.attachment_image(preview[1], self.query(target, "name"))
                self.respond(200, image, mime)
                return
            if target.path == "/api/attachments" and self.command == "POST":
                self.attachment()
                return
            if target.path == "/api/ambient-sounds" and self.command == "GET":
                sounds = [{"filename": item.name, "name": item.stem.replace("-", " ").title(),
                           "path": f"/original/audio/{item.name}"}
                          for item in sorted((ORIGINAL_PUBLIC / "audio").glob("*.mp3"))
                          if ORIGINAL_MEDIA.fullmatch(f"audio/{item.name}") and item.is_file() and not item.is_symlink()]
                self.json(200, {"sounds": sounds})
                return
            if target.path == "/api/ide-runtimes":
                if self.command == "GET":
                    try:
                        rows = self.server.agents.choices(refresh=self.query(target, "refresh") == "1")
                    except ValueError as error:
                        raise InputError(str(error)) from error
                    self.json(200, {"runtimes": rows})
                    return
                if self.command == "POST":
                    data = self.body(("name", "command", "args"), ("id",))
                    try:
                        runtimes = self.server.agents.add_custom(data)
                    except ValueError as error:
                        raise InputError(str(error)) from error
                    self.json(201, {"runtimes": runtimes})
                    return
            if target.path == "/api/chatgpt-auth/models" and self.command == "GET":
                try:
                    self.json(200, {"models": self.server.plan.models(refresh=self.query(target, "refresh") == "1")})
                except RuntimeError as error:
                    self.json(503, {"error": str(error)})
                return
            if self.server.auth_route(self, target) or self.server.conversation_route(self, target):
                return
            from chatgpt_import import route as import_chatgpt
            if import_chatgpt(self, target):
                return
        workspace_match = WORKSPACE_ROUTE.fullmatch(target.path)
        if workspace_match:
            try:
                self.workspace(workspace_match, target)
            except OSError as error:
                if error.errno in {errno.ELOOP, errno.ENOTDIR, errno.EACCES}:
                    raise InputError("Choose an accessible file inside the workspace.") from error
                raise
            except ValueError as error:
                raise InputError(str(error)) from error
            return
        native_match = NATIVE_ROUTE.fullmatch(target.path)
        if native_match:
            try:
                self.native(native_match, target)
            except ValueError as error:
                raise InputError(str(error)) from error
            except RuntimeError as error:
                self.json(503, {"error": str(error)})
            return
        simple_match = SIMPLE_CHAT_ROUTE.fullmatch(target.path)
        if simple_match:
            try:
                self.simple_chat(simple_match, target)
            except ValueError as error:
                raise InputError(str(error)) from error
            except RuntimeError as error:
                self.json(503, {"error": str(error)})
            return
        active_match = ACTIVE_TASKS_ROUTE.fullmatch(target.path)
        if active_match:
            self.active_tasks(active_match, target)
            return
        lifecycle_match = LIFECYCLE_ROUTE.fullmatch(target.path)
        if lifecycle_match:
            self.lifecycle(lifecycle_match, target)
            return
        match = MEMORY_ROUTE.fullmatch(target.path)
        explore_match = EXPLORE_ROUTE.fullmatch(target.path)
        library = self.server.library
        if self.command == "GET":
            if target.path == "/api/mycelia":
                mind = library.personal_ai()
                self.json(200, {"mycelia": [mind] if mind else []})
            elif match:
                self.json(200, {"memories": library.memories(match[1], self.query(target, "q"))})
            elif explore_match:
                try:
                    entry_id = unquote(explore_match[2], errors="strict")
                except UnicodeError as error:
                    raise InputError("Invalid memory ID.") from error
                self.json(200, library.inspect(explore_match[1], entry_id))
            elif target.path.startswith("/api/"):
                raise KeyError(target.path)
            else:
                self.asset(target.path)
        elif self.command == "POST" and match:
            self.json(201, library.capture(match[1], self.body(("text",))["text"]))
        else:
            raise KeyError(target.path)

    def handle_request(self):
        try:
            self.dispatch()
        except InputError as error:
            self.json(400, {"error": str(error)})
        except ReadOnlyError as error:
            self.json(403, {"error": str(error)})
        except (KeyError, FileNotFoundError):
            self.json(404, {"error": "Resource not found."})
        except FileExistsError:
            self.json(409, {"error": "The file already exists or has changed since you opened it."})
        except RuntimeError as error:
            self.json(503, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (sqlite3.Error, OSError, ValueError):
            traceback.print_exc()
            self.json(500, {"error": "The request could not be completed."})

    do_GET = handle_request
    do_POST = handle_request
    do_PUT = handle_request
    do_DELETE = handle_request


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    default_data = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    parser.add_argument("--data-root", type=Path, default=default_data / "control-room/personal")
    bundled_source = PUBLIC.parents[1] / "dependencies/mycelium"
    default_source = os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE") or (
        bundled_source if bundled_source.is_dir() else PUBLIC.parents[2] / "Mycelium"
    )
    parser.add_argument("--mycelium-source", type=Path, default=default_source)
    parser.add_argument("--mycelium-root", type=Path, default=None,
                        help="Directory that holds the Mycelium minds (default: the data root)")
    parser.add_argument("--attach", action="append", default=[], metavar="NAME=/ABS/PATH",
                        help="Register an offline memory store snapshot read-only")
    parser.add_argument("--workspace", type=Path, action="append", default=[])
    parser.add_argument("--agent-runtimes", type=Path, metavar="FILE",
                        help="JSON file of ACP agent commands and isolated settings")
    parser.add_argument("--core-registries", type=Path, metavar="FILE",
                        help="JSON file of trusted Control Room registries whose core cards this host may run")
    parser.add_argument("--omp-model", action="append", metavar="PROVIDER/MODEL",
                        help="Enable a credential-free Oh My Pi provider and its models; the first model is the default")
    requested_notifications = os.environ.get("CONTROL_ROOM_NOTIFICATIONS", "").strip().lower()
    parser.add_argument("--notifications", choices=notifications.MODES,
                        default=requested_notifications if requested_notifications in notifications.MODES else "auto",
                        help="Desktop notifications: auto (where a desktop session can show them), on, or off")
    parser.add_argument("--service", action="store_true", help="Print only the stable local address at startup")
    parser.add_argument("--print-launch-url", action="store_true",
                        help="Print a new private browser pairing link for the running local host")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.print_launch_url:
        try:
            pairing = Pairing.load(args.data_root)
            pairing.verify_running(args.port)
        except FileNotFoundError:
            parser.exit(1, "No local host pairing state was found. Start Control Room first.\n")
        except (OSError, sqlite3.Error, ValueError) as error:
            parser.exit(1, f"Could not open the local Control Room. {error}\n")
        print(pairing.launch_url(), flush=True)
        return

    # The mode this process was started with governs its notifications, and
    # nothing else in the host reads it: an unconfigured process stays inert.
    notifications.configure(args.notifications)

    from conversations import Conversations, route as conversation_route
    from acp_runtime import AgentRuntimes
    from core_presets import CorePresets
    from core_registry import CoreRegistryHub, RegistryPresets, load_registries
    from chatgpt_auth import ChatGPTAuth, route as auth_route
    from chatgpt_plan import ChatGPTPlan
    from native_runtime import Runtime
    from memory_models import MemoryModels
    from memory_processing import MemoryProcessing
    from openai_provider import OpenAICompatible
    from provider_templates import ProviderTemplates
    from workspaces import Workspaces
    from app_registry import AppRegistry

    try:
        library = Library(args.data_root, args.mycelium_source, args.attach, args.mycelium_root)
        workspaces = Workspaces(
            args.workspace, protected_roots=library.protected_roots(),
            store=library.root / "workspaces.json",
        )
        library.bind_workspaces(workspaces)
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except (ImportError, OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Startup failed. {error}\n")
    with server:
        try:
            server.chatgpt_auth = ChatGPTAuth(library.root, mind=library.personal_ai)
            server.auth_route = auth_route
            server.plan = ChatGPTPlan(server.chatgpt_auth)
            server.conversations = Conversations(library, library.root, plan=server.plan)
            server.runtime = Runtime(library.root, conversations=server.conversations, plan=server.plan)
            server.openai_providers = OpenAICompatible(library.root)
            server.provider_templates = ProviderTemplates(library.root)  # pyright: ignore[reportAttributeAccessIssue]
            # Which registries this host executes cores from, and how their
            # endpoints bind to its own providers, is deployment configuration.
            # A host started with at least one trusted registry is a personal
            # dashboard: it defers core and provider management to that registry.
            registries = load_registries(args.core_registries)
            server.core_registry = CoreRegistryHub(server.openai_providers, registries)
            server.personal_dashboard = bool(registries)
            server.agents = AgentRuntimes(library.root, server.conversations, server.runtime,
                                          args.agent_runtimes, args.omp_model, server.openai_providers,
                                          delegates=lambda card_id: server.presets.delegation_bindings(card_id),
                                          registry=server.core_registry)
            # Reads of the card store widen to the trusted registries; every
            # write stays on the personal store (see RegistryPresets).
            server.presets = RegistryPresets(
                CorePresets(library.root, server.agents, server.plan, server.openai_providers),
                server.core_registry)
            server.conversations.presets = server.presets
            from simple_chat import SimpleChat
            server.simple_chat = SimpleChat(library.root, library, server.presets,
                                            server.openai_providers, conversations=server.conversations, plan=server.plan,
                                            codex=server.runtime)
            server.conversations.memory_processing = MemoryProcessing(
                server.conversations, server.presets,
                MemoryModels(server.agents, server.plan, providers=server.openai_providers)
            )
            server.pairing = Pairing.start(library.root, server.server_port)
            # Optional applications register here; metadata only — the registry
            # never touches the active memory stores (see app_registry.py).
            server.app_registry = AppRegistry(library.root)
            # Centralised backup administration binds registered applications to
            # store scopes; revocation since binding closes every gate (backup_targets.py).
            from backup_targets import BackupTargets
            server.backup_targets = BackupTargets(library, server.app_registry)
            server.backup_targets.start()
            from notification_routing import MercuryBridge, NotificationRouter
            # Hygieia's health alerts leave through the connected Mercury assistant
            # over a shared-secret header — no browser session travels on that path.
            # A delivery that fails also raises one desktop alert per event, at most.
            server.notification_router = NotificationRouter(
                library.root,
                bridge=MercuryBridge(os.environ.get("CONTROL_ROOM_MERCURY_NOTIFY_SECRET", "")),
                notifier=notifications.default(),
            )
            server.notification_router.start()
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
            parser.exit(1, f"Startup failed. {error}\n")
        # A restart leaves any checkpoint it sealed with its continuation still
        # pending. Re-adopt them before the host serves, so a rollover continues
        # with no operator action; best effort, so one turn that cannot be
        # rebuilt stays pending rather than blocking startup.
        if storage_cutover.unit_name() == "control-room":
            server.agents.restart_host = lambda session: restart_for_checkpoint(server, session)
        server.agents.adopt_pending()
        server.library = library
        server.workspaces = workspaces
        server.conversation_route = conversation_route
        server.expected_host = server.pairing.host
        from dream_scheduler import DreamScheduler
        from dream_work import DreamWork
        work = DreamWork(server)
        scheduler = DreamScheduler(library.root, work.run, work.busy)
        setattr(server, "dream_work", work)
        setattr(server, "dream_scheduler", scheduler)
        # Automatic sweeps stay offline until phase 3 verifies retention and ownership.
        server.backup_scheduler = None
        from backup_scheduler import BackupScheduler
        # Opt-in automatic snapshots take the installation's single scheduler
        # lease; the backup scheduler stays offline until phase 3.
        server.autosave_scheduler = BackupScheduler(library, library.root, autostart=True,
                                                   run=library.autosave_all, policy=library.autosave_schedule,
                                                   cursor_name="autosave_scheduler.json")
        mind = library.personal_ai()
        label = mind["name"] if mind else "Your personal AI"
        if args.service:
            print(f"{label} ready at http://{server.expected_host}/", flush=True)
        else:
            print(f"{label} ready at {server.pairing.launch_url()}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                scheduler.close()
                server.autosave_scheduler.close()
                server.backup_targets.close()
                server.agents.close()
            finally:
                server.conversations.close()
                server.chatgpt_auth.close()


if __name__ == "__main__":
    main()

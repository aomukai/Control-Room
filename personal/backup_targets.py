"""Centralised backup administration for registered applications.

Control Room is the only required hub (design.md, "Centralised administration
for registered applications"): every operation binds to one target — a
registered application bound to exactly one store scope in this installation's
catalogue. Selecting a target never switches the active mind and never grants
access to another store; destinations, retention, quicksave slots and history
stay independent per target, and an unavailable target disables its actions
with no fallback.

Two adapters are real today:

- ``local`` — ``LocalLibraryAdapter(library, scope)`` drives this installation's
  Library primitives for one registered mind scope. The backup policy (root,
  interval, retention) is installation-wide by design: Settings owns it and
  every local target shares it; archives, quicksave slots and the backup index
  are per-scope already.
- ``mercury`` — ``MercuryAdapter`` loops back to mercury-next's ``/admin/*``
  interface over a shared secret. The endpoint is resolved from the app's
  registration at call time, never from a request-supplied URL. Authentication
  is ``X-Control-Room-Admin-Key``; the secret comes only from
  ``CONTROL_ROOM_MERCURY_ADMIN_SECRET`` and must differ from
  ``CONTROL_ROOM_MERCURY_NOTIFY_SECRET`` — a reused or missing secret disables
  the plane rather than falling back to the notify credential.
  Unreachable, revoked or mismatched targets are refused with no fallback and
  no mind-switching.

``ADAPTERS`` is the extension map: a future adapter (Hygieia, say) registers
here and every target route serves it unchanged.

Per-target state — binding, scheduling policy, cursor, observed destination
and a bounded operation history — persists in ``backup_targets.json`` at the
data root. One daemon thread services every due sweep; each target's cursor
follows the BackupScheduler shape (idle/running/interrupted/complete/error)
and a cursor found "running" after a restart is marked interrupted. Confirmed
recovery reuses the Library's own safeguards: ``restore`` and ``quickload``
require ``confirm: true``, and a quickload never replaces another mind's store.

Operator plane only: every route below requires an authenticated session; app
credentials never administer targets. The wire contract is documented in
BACKUP_TARGETS.md.
"""

from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app_registry import UnknownApp
from memories import InputError

FILE_NAME = "backup_targets.json"
VERSION = 1
MAX_HISTORY = 32
MAX_ERROR_BYTES = 256
RETRY_SECONDS = 900
POLL_SECONDS = 15.0
# An administration operation may archive or restore a whole store over
# loopback; the bound is generous but finite, so a wedged target never holds
# an operator request open forever.
ADMIN_TIMEOUT = 30.0
CURSOR_STATES = ("idle", "running", "interrupted", "complete", "error")
OPERATIONS = frozenset({"status", "policy", "backup", "prune", "previewRestore",
                        "restore", "quicksave", "quickload", "checkpoint"})
# Operations that delete archives or replace the target's memory store: the
# caller must confirm explicitly, mirroring the Library's own guards.
CONFIRMED = {"prune": "Confirm pruning before archives are removed.",
             "restore": "Confirm the restore before it replaces the target's memory store.",
             "quickload": "Confirm the quickload before it replaces the target's memory store."}


class UnknownTarget(Exception):
    """No binding exists for this application id."""

    def __init__(self, app_id):
        super().__init__(app_id)
        self.app_id = app_id


class TargetUnavailable(Exception):
    """The target refused: unreachable, revoked, or its store is unavailable."""


class TargetMismatch(Exception):
    """The bound store or the answering service is not the registered one."""


def _iso(timestamp):
    return timestamp.isoformat()


def _now():
    return datetime.now(timezone.utc)


def _parse(text):
    if not text:
        return None
    result = datetime.fromisoformat(text)
    if result.tzinfo is None:
        raise ValueError("Invalid backup target timestamp.")
    return result


def _truncate(detail):
    raw = str(detail).encode("utf-8")
    if len(raw) <= MAX_ERROR_BYTES:
        return str(detail)
    return raw[:MAX_ERROR_BYTES].decode("utf-8", "replace")


def _empty_cursor():
    return dict(state="idle", detail="", lastRun=None, lastError=None,
                nextDue=None, lastAttempt=None, retryAt=None, interval=None)


# ---- adapters ----------------------------------------------------------------


class TargetAdapter:
    """The contract every backup-administration adapter implements.

    ``describe()`` reports identity and availability with no side effects;
    ``operation(name, payload)`` performs exactly one administration operation
    against the bound store and returns its JSON-serialisable result. Neither
    may fall back to another mind or another store.
    """

    name = ""

    def describe(self):
        raise NotImplementedError

    def operation(self, name, payload):
        raise NotImplementedError


class LocalLibraryAdapter(TargetAdapter):
    """Drive one registered mind's scope through this installation's Library.

    The bound scope is re-checked against the catalogue on every operation: a
    mind retired after binding surfaces ``TargetMismatch`` and never silently
    redirects to the active mind.
    """

    name = "local"

    def __init__(self, library, scope):
        self.library = library
        self.scope = scope

    def describe(self):
        active = self.library.personal_ai()
        description = {"adapter": self.name, "scope": self.scope,
                       "registered": self.scope in self.library.registered_ids(),
                       "activeMind": bool(active and active["id"] == self.scope)}
        if description["registered"]:
            try:
                description["storePath"] = str(self.library.store_path(self.scope))
            except (OSError, ValueError, sqlite3.Error):
                description["storePath"] = None
        return description

    def _require(self):
        if self.scope not in self.library.registered_ids():
            raise TargetMismatch(f"The bound scope {self.scope!r} is no longer registered.")

    def operation(self, name, payload):
        self._require()
        library = self.library
        if name == "status":
            return {"policy": library.backup_policy(),
                    "archives": library.backup_index(self.scope),
                    "quicksave": library.quicksave_status(self.scope)}
        if name == "policy":
            interval = payload.get("intervalHours")
            retention = payload.get("retention")
            if interval is None and retention is None:
                return library.backup_policy()
            return library.set_backup_policy(interval_hours=interval, retention=retention)
        if name == "backup":
            return library.backup_mind(self.scope, kind=payload.get("kind", "manual"))
        if name == "prune":
            return library.prune_backups(self.scope, confirm=True)
        if name == "previewRestore":
            return library.preview_restore(self.scope, payload.get("archive"),
                                           digest=payload.get("digest"))
        if name == "restore":
            # The manager enforces ``confirm``; the Library re-checks it here so
            # no other caller can reach the store unconfirmed.
            return library.restore_backup(self.scope, payload.get("archive"),
                                          confirm=True, digest=payload.get("digest"))
        if name == "quicksave":
            return library.quicksave_mind(self.scope)
        if name == "quickload":
            # The Library refuses a quickload whose scope is not the active
            # mind: no fallback, no silent mind-switching.
            return library.quickload_mind(self.scope, confirm=True)
        if name == "checkpoint":
            return library.checkpoint_mind(self.scope, name=payload.get("name"))
        raise InputError(f"Unknown backup operation {name!r}.")


def _admin_secret():
    """The shared secret for ``/admin/*``: admin environment only, never reused.

    Empty when unset or when equal to ``CONTROL_ROOM_MERCURY_NOTIFY_SECRET``:
    administration and notification credentials are independent planes.
    """
    secret = os.environ.get("CONTROL_ROOM_MERCURY_ADMIN_SECRET", "")
    if not secret or secret == os.environ.get("CONTROL_ROOM_MERCURY_NOTIFY_SECRET", ""):
        return ""
    return secret


def _refusal(status, payload):
    message = ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or "")
    elif isinstance(error, str):
        message = error
    return f"The target answered {status}" + (f": {message}" if message else ".")


def _admin_request(url, method, path, payload=None):
    """One ``/admin/*`` call; returns ``(status, parsed dict)``.

    Mirrors the mercury_settings contract: HTTP errors come back as a status
    and body, connection failures raise (``OSError``/``HTTPException``). The
    shared-secret header is the only credential — no browser session travels
    on this path.
    """
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    connection = (HTTPSConnection(host, parts.port or 443, timeout=ADMIN_TIMEOUT)
                  if parts.scheme == "https"
                  else HTTPConnection(host, parts.port or 80, timeout=ADMIN_TIMEOUT))
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"X-Control-Room-Admin-Key": _admin_secret(), "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    try:
        connection.request(method, path, body, headers)
        with connection.getresponse() as response:
            raw = response.read()
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError):
                parsed = {}
            return response.status, parsed if isinstance(parsed, dict) else {}
    finally:
        connection.close()


class MercuryAdapter(TargetAdapter):
    """Drive a registered application's own administration interface.

    The endpoint comes from the app's registration — never from the request —
    and every answer is checked against this installation's view of it. An
    unreachable or refused target raises ``TargetUnavailable``; an endpoint
    that answers as another service raises ``TargetMismatch``. Neither falls
    back to another mind or store.
    """

    name = "mercury"
    SERVICE = "mercury"

    def __init__(self, registry, app_id, transport=None):
        self.registry = registry
        self.app_id = app_id
        self.transport = transport or _admin_request

    def _endpoint(self):
        record = self.registry.get(self.app_id)  # UnknownApp surfaces to the route
        endpoint = record["endpoint"]
        if not endpoint:
            raise TargetUnavailable(
                f"The registration for {self.app_id!r} names no management endpoint.")
        return endpoint

    def _call(self, method, path, payload=None):
        """One transport call; a connection failure becomes TargetUnavailable so
        every caller reports an unreachable target instead of crashing."""
        try:
            return self.transport(self._endpoint(), method, path, payload)
        except (OSError, HTTPException) as error:
            raise TargetUnavailable(
                f"The management endpoint for {self.app_id!r} did not answer ({error})."
            ) from error

    def describe(self):
        status, payload = self._call("GET", "/admin/describe")
        if not 200 <= status < 300:
            raise TargetUnavailable(_refusal(status, payload))
        if payload.get("service") != self.SERVICE:
            raise TargetMismatch(f"The management endpoint answered as "
                                 f"{payload.get('service')!r}, not {self.SERVICE!r}.")
        return {"adapter": self.name, "appId": self.app_id,
                "activeStore": payload.get("activeStore")}

    def operation(self, name, payload):
        if name not in OPERATIONS:
            raise InputError(f"Unknown backup operation {name!r}.")
        status, parsed = self._call("POST", "/admin/operations",
                                    {"name": name, "payload": payload})
        if not 200 <= status < 300:
            raise TargetUnavailable(_refusal(status, parsed))
        service = parsed.get("service")
        if service is not None and service != self.SERVICE:
            raise TargetMismatch(f"The management endpoint answered as "
                                 f"{service!r}, not {self.SERVICE!r}.")
        result = parsed.get("result")
        return result if isinstance(result, dict) else parsed


# The extension map: register an adapter class here and every target route
# serves it. Hygieia's future administration joins these two.
ADAPTERS = {"local": LocalLibraryAdapter, "mercury": MercuryAdapter}


# ---- manager -----------------------------------------------------------------


class BackupTargets:
    """Operator-plane backup administration over registered applications.

    One binding per application id; every operation re-checks the registration
    and its enrolment so a revocation since binding closes every gate until a
    fresh approval (the app_registry fail-closed semantics). The scheduling
    thread is single and lock-serialised: loopback administration does not
    justify concurrent sweeps, and one lock keeps cursors, histories and the
    state file consistent without further machinery.
    """

    def __init__(self, library, registry, *, now=None, transport=None,
                 poll_seconds=POLL_SECONDS):
        self._library = library
        self._registry = registry
        self._now = now or _now
        self._transport = transport
        self._poll = poll_seconds
        self._path = Path(library.root) / FILE_NAME
        self._lock = threading.RLock()
        with self._lock:
            self._targets = self._load()
        self._stop = threading.Event()
        self._thread = None

    # -- persistence -----------------------------------------------------------

    def _load(self):
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != VERSION \
                or not isinstance(data.get("targets"), dict):
            raise ValueError(f"{FILE_NAME} is not a valid backup-target state file.")
        return {app_id: self._check(app_id, record) for app_id, record in data["targets"].items()}

    def _check(self, app_id, record):
        """Validate one persisted target; anything unexpected fails the load."""
        if not isinstance(record, dict):
            raise ValueError(f"The target {app_id!r} is not a JSON object.")
        adapter = record.get("adapter")
        if adapter not in ADAPTERS:
            raise ValueError(f"The target {app_id!r} names an unknown adapter.")
        scope = record.get("scope")
        if scope is not None and not isinstance(scope, str):
            raise ValueError(f"The target {app_id!r} binds a non-text scope.")
        policy = record.get("policy")
        if not isinstance(policy, dict):
            raise ValueError(f"The target {app_id!r} carries no policy object.")
        interval = policy.get("intervalHours", 0)
        if isinstance(interval, bool) or not isinstance(interval, int) \
                or not 0 <= interval <= 24 * 365:
            raise ValueError(f"The target {app_id!r} carries an invalid schedule interval.")
        cursor = record.get("cursor")
        if not isinstance(cursor, dict):
            raise ValueError(f"The target {app_id!r} carries no cursor object.")
        clean = _empty_cursor()
        clean.update({key: cursor[key] for key in clean if key in cursor})
        if clean["state"] not in CURSOR_STATES:
            raise ValueError(f"The target {app_id!r} has an unknown cursor state.")
        for key in ("lastRun", "nextDue", "lastAttempt", "retryAt"):
            if clean[key] is not None:
                _parse(clean[key])
        if clean["state"] == "running":
            clean.update(state="interrupted", detail="Interrupted before completion")
        history = record.get("history")
        if not isinstance(history, list) or len(history) > MAX_HISTORY:
            raise ValueError(f"The target {app_id!r} carries an invalid history.")
        for entry in history:
            if not isinstance(entry, dict) or not {"at", "operation", "ok", "detail"} <= set(entry):
                raise ValueError(f"The target {app_id!r} has a malformed history entry.")
        destination = record.get("destination")
        if destination is not None:
            if not isinstance(destination, dict) or not {"root", "folder"} <= set(destination):
                raise ValueError(f"The target {app_id!r} has an invalid destination.")
        return {"appId": app_id, "adapter": adapter, "scope": scope,
                "policy": {"intervalHours": interval}, "cursor": clean,
                "destination": destination, "history": [dict(e) for e in history]}

    def _save(self):
        text = json.dumps({"version": VERSION,
                           "targets": {key: self._targets[key] for key in sorted(self._targets)}},
                          indent=2, sort_keys=True) + "\n"
        temporary = self._path.with_name(self._path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, self._path)

    # -- binding (operator plane) ------------------------------------------------

    def bind(self, app_id, adapter_name, *, scope=None, interval_hours=0):
        """Bind one registered application to exactly one store scope."""
        with self._lock:
            self._registry.get(app_id)  # UnknownApp surfaces to the route
            if not self._registry.enrolled(app_id):
                raise TargetUnavailable(f"The enrolment for {app_id!r} is revoked or spent.")
            if adapter_name not in ADAPTERS:
                raise InputError(f"Unknown backup adapter {adapter_name!r}.")
            if isinstance(interval_hours, bool) or not isinstance(interval_hours, int) \
                    or not 0 <= interval_hours <= 24 * 365:
                raise InputError("Choose a schedule interval between 0 and 8760 hours.")
            if adapter_name == "local":
                if not isinstance(scope, str) or scope not in self._library.registered_ids():
                    raise InputError("Bind the target to a registered mind.")
            self._targets[app_id] = {"appId": app_id, "adapter": adapter_name, "scope": scope,
                                     "policy": {"intervalHours": interval_hours},
                                     "cursor": _empty_cursor(), "destination": None,
                                     "history": []}
            self._save()
            return self._public(app_id)

    def unbind(self, app_id):
        with self._lock:
            if app_id not in self._targets:
                raise UnknownTarget(app_id)
            del self._targets[app_id]
            self._save()

    def _public(self, app_id):
        record = dict(self._targets[app_id])
        record["policy"] = dict(record["policy"])
        record["cursor"] = dict(record["cursor"])
        record["history"] = [dict(entry) for entry in record["history"]]
        return record

    def get(self, app_id):
        """The binding plus a live description; an unavailable target is reported,
        never raised away — its actions stay disabled until it answers again."""
        with self._lock:
            if app_id not in self._targets:
                raise UnknownTarget(app_id)
            view = {"target": self._public(app_id)}
            try:
                view["description"] = self._adapter(app_id).describe()
            except (TargetUnavailable, TargetMismatch) as error:
                view["unavailable"] = str(error)
        return view

    def list(self):
        with self._lock:
            app_ids = sorted(self._targets)
        return [self.get(app_id) for app_id in app_ids]

    def _adapter(self, app_id):
        record = self._targets[app_id]
        if record["adapter"] == "local":
            return LocalLibraryAdapter(self._library, record["scope"])
        return MercuryAdapter(self._registry, app_id, transport=self._transport)

    # -- operations ---------------------------------------------------------------

    def operation(self, app_id, name, payload):
        with self._lock:
            if app_id not in self._targets:
                raise UnknownTarget(app_id)
            record = self._targets[app_id]
            self._registry.get(app_id)  # deregistration surfaces as UnknownApp
            if not self._registry.enrolled(app_id):
                raise TargetUnavailable(f"The enrolment for {app_id!r} is revoked or spent.")
            message = CONFIRMED.get(name)
            if message is not None and payload.get("confirm") is not True:
                raise InputError(message)
            adapter = self._adapter(app_id)
        try:
            result = adapter.operation(name, payload)
        except Exception as error:
            self._record(app_id, name, False, error)
            raise
        self._record(app_id, name, True, "")
        if record["adapter"] == "local" and isinstance(result, dict) and result.get("path"):
            with self._lock:
                entry = self._targets[app_id]
                entry["destination"] = {"root": str(self._library.backup_root()),
                                        "folder": str(Path(result["path"]).parent)}
                self._save()
        return result

    def _record(self, app_id, name, ok, error):
        with self._lock:
            entry = self._targets[app_id]
            detail = "" if ok else _truncate(error if not isinstance(error, str)
                                             else error or type(error).__name__)
            entry["history"].append({"at": _iso(self._now()), "operation": name,
                                     "ok": bool(ok), "detail": detail})
            del entry["history"][:-MAX_HISTORY]
            self._save()

    # -- scheduled sweeps -----------------------------------------------------------

    def tick(self):
        """Service every target whose schedule is due; re-seed changed policies."""
        now = self._now()
        with self._lock:
            for app_id in sorted(self._targets):
                cursor = self._targets[app_id]["cursor"]
                hours = self._targets[app_id]["policy"]["intervalHours"]
                if hours != cursor["interval"] or (hours and not cursor["nextDue"]):
                    origin = _parse(cursor["lastRun"]) or now
                    due_at = origin + timedelta(hours=hours) if hours else None
                    cursor.update(nextDue=_iso(due_at) if due_at else None,
                                  interval=hours, retryAt=None)
                    self._save()
                pending = [value for value in (_parse(cursor["nextDue"]),
                                               _parse(cursor["retryAt"])) if value]
                target = min(pending) if pending else None
                if target and now >= target:
                    self._sweep(app_id, now)

    def _sweep(self, app_id, now):
        with self._lock:
            self._targets[app_id]["cursor"].update(
                state="running", lastAttempt=_iso(now), lastError=None)
            self._save()
        try:
            self.operation(app_id, "backup", {"kind": "scheduled"})
            error = None
        except Exception as exc:
            error = _truncate(exc if str(exc) else type(exc).__name__)
        with self._lock:
            entry = self._targets[app_id]
            cursor = entry["cursor"]
            if error:
                retry = now + timedelta(seconds=RETRY_SECONDS)
                cursor.update(state="error", lastError=error, detail="", retryAt=_iso(retry))
            else:
                hours = entry["policy"]["intervalHours"]
                due_at = now + timedelta(hours=hours) if hours else None
                cursor.update(state="complete", detail="Archived.", lastRun=_iso(now),
                              nextDue=_iso(due_at) if due_at else None, retryAt=None)
            self._save()

    def start(self):
        with self._lock:
            if self._thread is not None or self._stop.is_set():
                return
            self._thread = threading.Thread(target=self._loop, name="backup-targets",
                                            daemon=True)
            self._thread.start()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logging.exception("Backup target scheduling failed")
            self._stop.wait(self._poll)

    def close(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)


# ---- HTTP surface ---------------------------------------------------------------


def _method_not_allowed(handler, allowed):
    handler.json(405, {"error": f"Use {allowed} for this request."})


def route(handler, match):
    """Serve ``/api/targets`` routes; every handled request leaves with a response.

    The operator plane alone: an authenticated session lists, binds, describes
    and operates; app credentials never administer targets. Domain refusals are
    answered here; ``InputError`` and ``KeyError`` surface through the host's
    own error mapping (400 and 404).
    """
    if not handler.authenticated():
        handler.json(401, {"error": "Sign in to Control Room to administer backup targets."})
        return
    targets = handler.server.backup_targets
    app_id = match[1]
    action = match[2]
    method = handler.command
    try:
        if app_id is None and action is None:
            if method == "GET":
                handler.json(200, {"targets": targets.list()})
            elif method == "POST":
                payload = handler.body(("appId", "adapter"), ("scope", "intervalHours"))
                interval = payload.get("intervalHours")
                view = targets.bind(payload["appId"], payload["adapter"],
                                    scope=payload.get("scope"),
                                    interval_hours=0 if interval is None else interval)
                handler.json(200, {"target": view})
            else:
                _method_not_allowed(handler, "GET or POST /api/targets")
            return
        if app_id is not None and action is None:
            if method == "GET":
                handler.json(200, targets.get(app_id))
            elif method == "DELETE":
                if handler.headers.get("Content-Length") or handler.headers.get("Transfer-Encoding"):
                    handler.body((), ())  # consume any sent body before answering
                targets.unbind(app_id)
                handler.json(200, {"unbound": app_id})
            else:
                _method_not_allowed(handler, f"GET or DELETE /api/targets/{app_id}")
            return
        if method == "POST":
            payload = handler.body(("name",), ("payload",))
            data = payload.get("payload")
            if data is None:
                data = {}
            if not isinstance(data, dict):
                raise InputError("The operation payload must be a JSON object.")
            handler.json(200, {"result": targets.operation(app_id, payload["name"], data)})
        else:
            _method_not_allowed(handler, f"POST /api/targets/{app_id}/operations")
    except UnknownTarget as error:
        handler.json(404, {"error": f"No backup target for application {error.app_id!r}."})
    except UnknownApp as error:
        handler.json(404, {"error": f"No registered application with id {error.app_id!r}."})
    except TargetUnavailable as error:
        handler.json(503, {"error": str(error)})
    except TargetMismatch as error:
        handler.json(409, {"error": str(error)})
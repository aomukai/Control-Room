"""Notification routing: Hygieia health-check events delivered through Mercury with a local fallback.

Hygieia posts one strict event per health check. Control Room validates it, stores
a fixed template message derived from its severity — never the report's own text —
and hands it to the connected Mercury assistant over a shared-secret header — no
browser session travels on that path. When Mercury is unreachable, unconfigured or
answers nothing, the alert stays **pending** in a durable local queue and is retried
on a bounded exponential backoff until it expires. Each failed delivery also raises
at most one desktop alert per event through an injected notifier — never repeated
across retries or restarts — and no model is invoked anywhere: the only I/O is the
registry file, the notifier and the bridge transport handed to this module.

Events are deduplicated by their own id: resubmitting one returns the stored alert
with ``duplicate: true`` and no redelivery. An operator (or any registered app) may
ack an alert; acking is idempotent. Alerts are pruned to the newest ``MAX_STORED``
terminal records so the file cannot grow without bound.

Retry is pull-driven: ``pump()`` runs on ingest, list and ack, and a sweeper thread
(``start()``) runs it periodically. A host that sits idle with no traffic and no
sweeper does not retry until something calls ``pump()``; delivery state and expiry
are derived from stored timestamps, so a restart resumes the same picture.

Authentication mirrors the application registry: ingesting requires the producing
app's own credential **and** an operator enrolment granting it the ``notify`` role
(the session alone cannot ingest), while reads and acks accept the operator session
or any registered app's credential.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from app_registry import (CredentialMismatch, NotEnrolled, READ_AUTH_ERROR, RoleRequired,
                          UnboundEnrollment, UnknownApp, WRITE_AUTH_ERROR, _authorized, _credentials)
from memories import InputError

FILE_NAME = "notification_routing.json"
VERSION = 1
MAX_STORED = 512
MAX_ERROR_BYTES = 256

SEVERITIES = ("green", "yellow", "red")
URGENCY = {"green": "low", "yellow": "normal", "red": "critical"}
TEMPLATES = {
    "green": "Hygieia has conducted a health check.",
    "yellow": "Hygieia has conducted a health check and found possible issues.",
    "red": "Hygieia has conducted a health check and recommends immediate action.",
}
STATUSES = ("pending", "delivered", "acked", "expired")

SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
REPORT_ID_PATTERN = re.compile(r"[\x21-\x7e]{1,128}")


class UnknownAlert(Exception):
    """No stored alert carries this event id."""

    def __init__(self, alert_id):
        super().__init__(alert_id)
        self.alert_id = alert_id


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _parse_iso(text):
    return datetime.fromisoformat(text).timestamp()


def _clean_slug(value, label):
    if not isinstance(value, str) or not SLUG_PATTERN.fullmatch(value):
        raise InputError(f"{label} is a lowercase slug of at most 64 characters: a-z, 0-9, dots, underscores and hyphens.")
    return value


def _clean_severity(severity):
    if severity not in SEVERITIES:
        raise InputError("Send severity as one of: green, yellow, red.")
    return severity


def _clean_report_id(report_id):
    """An opaque handle for the producer's own report; its text is never interpreted."""
    if not isinstance(report_id, str) or not REPORT_ID_PATTERN.fullmatch(report_id):
        raise InputError("A report id is 1-128 printable ASCII characters with no spaces.")
    return report_id


_ALERT_KEYS = {"id", "type", "severity", "reportId", "message", "createdAt", "attempts",
               "nextAttemptAt", "status", "deliveredAt", "via", "lastError", "ackedAt",
               "complete", "localNotifiedAt"}


def _check_alert(alert_id, record):
    """Structural validation of a stored alert; anything else fails startup loudly."""
    if not isinstance(record, dict) or set(record) != _ALERT_KEYS:
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} has unexpected fields.")
    if record["id"] != alert_id:
        raise ValueError(f"{FILE_NAME} entry for {alert_id!r} carries id {record['id']!r}.")
    for key in ("type", "severity", "reportId", "message"):
        if not isinstance(record[key], str):
            raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed {key}.")
    if record["severity"] not in SEVERITIES:
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} carries severity {record['severity']!r}.")
    if type(record["complete"]) is not bool:
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed complete flag.")
    local_notified = record["localNotifiedAt"]
    if local_notified is not None:
        if not isinstance(local_notified, str):
            raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed localNotifiedAt.")
        datetime.fromisoformat(local_notified)
    if record["status"] not in STATUSES:
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} carries status {record['status']!r}.")
    via = record["via"]
    if via is not None and via not in ("mercury", "local"):
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} carries an unknown delivery route {via!r}.")
    if type(record["attempts"]) is not int or record["attempts"] < 0:
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed attempt count.")
    for key in ("createdAt", "nextAttemptAt"):
        value = record[key]
        if value is None and key == "nextAttemptAt" and record["status"] != "pending":
            continue  # a terminal alert has nothing left to schedule
        if not isinstance(value, str):
            raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed {key}.")
        datetime.fromisoformat(value)
    delivered_at = record["deliveredAt"]
    if delivered_at is not None:
        if not isinstance(delivered_at, str):
            raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed deliveredAt.")
        datetime.fromisoformat(delivered_at)
    acked_at = record["ackedAt"]
    if acked_at is not None:
        if not isinstance(acked_at, str):
            raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed ackedAt.")
        datetime.fromisoformat(acked_at)
    last_error = record["lastError"]
    if last_error is not None and not isinstance(last_error, str):
        raise ValueError(f"{FILE_NAME} entry {alert_id!r} has a malformed lastError.")
    return record


class NotificationRouter:
    """Durable health-check alerts plus Mercury delivery with a bounded local retry.

    ``now`` defaults to ``time.time``; tests inject a fixed clock. ``bridge`` is any
    callable, or any object with a ``deliver(event)`` method receiving one strict
    event dict — truthy (or no raise) on success, falsy or raising on failure.
    ``notifier`` is any object with a ``notify(...)`` method: when a delivery fails,
    at most one desktop alert per event fires through it, ever — the durable
    ``localNotifiedAt`` flag keeps retries and restarts silent. Alerts survive
    restarts inside ``notification_routing.json``; nothing is delivered from a
    background scan of processes or filesystems.
    """

    def __init__(self, root, now=None, bridge=None, notifier=None, sweeper_interval=60,
                 backoff_base=10, backoff_cap=600, max_age=86400):
        self._path = Path(root) / FILE_NAME
        self._now = now or time.time
        self.bridge = bridge
        self.notifier = notifier
        self.sweeper_interval = max(0.01, float(sweeper_interval))
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.max_age = max_age
        self._lock = threading.RLock()
        self._sweeper = None
        self._stopping = None
        with self._lock:
            self._alerts = self._load()

    # ---- persistence -------------------------------------------------------

    def _load(self):
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("alerts"), dict):
            raise ValueError(f"{FILE_NAME} is not a valid notification routing store.")
        alerts = {}
        for alert_id, record in data["alerts"].items():
            if not SLUG_PATTERN.fullmatch(alert_id):
                raise ValueError(f"{FILE_NAME} entry key {alert_id!r} is not a valid event id.")
            alerts[alert_id] = _check_alert(alert_id, record)
        return alerts

    def _save(self):
        text = json.dumps({"version": VERSION, "alerts": self._alerts}, indent=2, sort_keys=True) + "\n"
        temporary = self._path.with_name(self._path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, self._path)

    # ---- reads -------------------------------------------------------------

    def _public(self, record):
        return {key: (list(record[key]) if isinstance(record[key], list) else record[key])
                for key in sorted(_ALERT_KEYS)}

    def get(self, alert_id):
        _clean_slug(alert_id, "Event id")
        with self._lock:
            record = self._alerts.get(alert_id)
            if record is None:
                raise UnknownAlert(alert_id)
            return self._public(record)

    def list(self):
        """Every stored alert, oldest first by creation time then by id."""
        with self._lock:
            ordered = sorted(self._alerts.values(), key=lambda record: (record["createdAt"], record["id"]))
            return [self._public(record) for record in ordered]

    # ---- mutations ---------------------------------------------------------

    def ingest(self, event_id, type_, severity, report_id, complete):
        """Store one validated health-check event and attempt delivery. Returns ``(public, duplicate)``.

        The message is a fixed template for the severity: the producer's report text
        never enters the store, only its opaque ``reportId``. Resubmitting an id
        already stored returns the existing alert untouched, with no redelivery.
        """
        event_id = _clean_slug(event_id, "Event id")
        type_ = _clean_slug(type_, "Event type")
        severity = _clean_severity(severity)
        report_id = _clean_report_id(report_id)
        if type(complete) is not bool:
            raise InputError("Send complete as true or false.")
        if not complete and severity == "green":
            raise InputError("An incomplete health check cannot be green; send yellow or red.")
        with self._lock:
            existing = self._alerts.get(event_id)
            if existing is not None:
                return self._public(existing), True
            now_iso = _iso(self._now())
            record = {
                "id": event_id, "type": type_, "severity": severity, "reportId": report_id,
                "message": TEMPLATES[severity], "createdAt": now_iso, "attempts": 0,
                "nextAttemptAt": now_iso,  # due immediately: ingest pumps below
                "status": "pending", "deliveredAt": None, "via": None,
                "lastError": None, "ackedAt": None,
                "complete": complete, "localNotifiedAt": None,
            }
            self._alerts[event_id] = record
            self._pump_locked()
            self._prune_locked()
            return self._public(record), False

    def ack(self, alert_id):
        """Mark an alert acknowledged; idempotent. Unknown ids raise ``UnknownAlert``."""
        _clean_slug(alert_id, "Event id")
        with self._lock:
            record = self._alerts.get(alert_id)
            if record is None:
                raise UnknownAlert(alert_id)
            self._pump_locked()
            if record["status"] != "acked":
                record["status"] = "acked"
                record["ackedAt"] = _iso(self._now())
                record["nextAttemptAt"] = None
                self._save()
                self._prune_locked()
            return self._public(record)

    def pump(self):
        """Expire stale alerts and attempt every delivery that is due."""
        with self._lock:
            self._pump_locked()

    def _pump_locked(self):
        now = self._now()
        for record in self._alerts.values():
            if record["status"] != "pending":
                continue
            if now - _parse_iso(record["createdAt"]) > self.max_age:
                record["status"] = "expired"       # no further retries; the record stays for audit
                record["nextAttemptAt"] = None
                self._save()
                continue
            if _parse_iso(record["nextAttemptAt"]) <= now:
                self._attempt_locked(record)
                self._save()

    def _attempt_locked(self, record):
        """One delivery attempt. Success delivers through Mercury; anything else stays pending."""
        bridge = self.bridge
        outcome = False
        error = None
        if bridge is None:
            error = "No notification bridge is configured for this host."
        else:
            try:
                deliver = getattr(bridge, "deliver", bridge)
                if not callable(deliver):
                    raise TypeError("The bridge is neither callable nor a deliver() method.")
                event = {"eventId": record["id"], "type": record["type"],
                         "severity": record["severity"], "reportId": record["reportId"],
                         "complete": record["complete"]}
                outcome = bool(deliver(event))
                if not outcome:
                    error = "The notification bridge returned no confirmation."
            except Exception as detail:  # OSError, HTTPException, anything the adapter raises
                error = f"{type(detail).__name__}: {detail}"[:MAX_ERROR_BYTES]
        now_iso = _iso(self._now())
        if outcome:
            record["status"] = "delivered"
            record["via"] = "mercury"
            record["deliveredAt"] = now_iso
            record["nextAttemptAt"] = None
            record["lastError"] = None
            return
        # Local fallback: the alert stays durable and is retried on a bounded backoff.
        record["attempts"] += 1
        record["via"] = "local"
        record["lastError"] = error
        record["nextAttemptAt"] = _iso(self._now() + min(self.backoff_cap,
                                                         self.backoff_base * 2 ** (record["attempts"] - 1)))
        self._notify_local_locked(record)

    def _notify_local_locked(self, record):
        """At most one desktop alert per event, ever — across retries and restarts.

        ``localNotifiedAt`` is the durable flag: stamped only when the notifier
        actually delivered. An inert notifier (mode off, no desktop session) leaves
        it unset so a later attempt may still fire; a delivered one is never repeated.
        A raising notifier must never break the pump, so this whole path is guarded.
        """
        notifier = self.notifier
        if notifier is None or record["localNotifiedAt"] is not None:
            return
        try:
            fired = notifier.notify(f"notification-routing:{record['id']}", record["message"],
                                    title="Hygieia health check",
                                    urgency=URGENCY[record["severity"]])
        except Exception:
            return  # a bad notifier must never kill the pump or lose the retry
        if fired:
            record["localNotifiedAt"] = _iso(self._now())

    def _prune_locked(self):
        """Keep the newest ``MAX_STORED`` terminal alerts; pending work is never pruned."""
        terminal = sorted((record for record in self._alerts.values() if record["status"] != "pending"),
                          key=lambda record: (record["deliveredAt"] or record["ackedAt"]
                                              or record["createdAt"], record["id"]))
        for record in terminal[:max(0, len(terminal) - MAX_STORED)]:
            del self._alerts[record["id"]]
        self._save()

    # ---- sweeper -----------------------------------------------------------

    def start(self):
        """Run ``pump()`` on a daemon thread. Idempotent; ``stop()`` ends it."""
        with self._lock:
            if self._sweeper is not None:
                return
            self._stopping = threading.Event()
            stopping = self._stopping

            def loop():
                while not stopping.is_set():
                    if stopping.wait(self.sweeper_interval):
                        return
                    try:
                        self.pump()
                    except Exception:  # a bad bridge must never kill the sweeper
                        pass

            thread = threading.Thread(target=loop, name="notification-sweeper", daemon=True)
            thread.start()
            self._sweeper = thread

    def stop(self):
        with self._lock:
            stopping, thread = self._stopping, self._sweeper
            self._stopping = self._sweeper = None
        if stopping is not None:
            stopping.set()
        if thread is not None:
            thread.join(timeout=5)


# ---- the production bridge -------------------------------------------------


def mercury_transport(key, event):
    """POST one notification event to Mercury's loopback tool proxy; returns ``(status, payload)``."""
    from mercury_settings import base_url, notify
    return notify(base_url(), key, event)


class DeliveryRefused(Exception):
    """Mercury answered with a status and reason; the router keeps the alert pending."""

    def __init__(self, status, message=""):
        super().__init__(f"Mercury answered {status}: {message}" if message else f"Mercury answered {status}.")
        self.status = status


class MercuryBridge:
    """Deliver alerts through the connected Mercury assistant.

    The proxy authenticates with a shared secret header and nothing else: no browser
    session, no loopback cookie travels on this path, so an unrelated Control Room
    port cannot deliver through it. Any transport may be injected for tests. Only a
    2xx answer counts as success — including the duplicate confirmation — and any
    other status raises ``DeliveryRefused`` carrying Mercury's own reason, which the
    router records verbatim in ``lastError``.
    """

    def __init__(self, key="", transport=None):
        self.key = key
        self.transport = transport or mercury_transport

    def deliver(self, event):
        status, payload = self.transport(self.key, event)
        if 200 <= status < 300:
            return True
        message = ""
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
            elif isinstance(error, str):
                message = error
        raise DeliveryRefused(status, message)


# ---- HTTP surface ----------------------------------------------------------

def _method_not_allowed(handler, allowed):
    handler.json(405, {"error": f"Use {allowed} for this request."})


def _ingest(handler, router, registry):
    credentials = _credentials(handler)
    if credentials is None:
        handler.json(401, {"error": WRITE_AUTH_ERROR})
        return
    app_id, secret = credentials
    registry._authenticate(app_id, secret)  # UnknownApp, CredentialMismatch, UnboundEnrollment and NotEnrolled surface via route()
    if not registry.has_role(app_id, "notify"):
        raise RoleRequired(app_id, "notify")
    payload = handler.body(("id", "type", "severity", "reportId", "complete"), ())
    alert, duplicate = router.ingest(payload["id"], payload["type"], payload["severity"],
                                     payload["reportId"], payload["complete"])
    handler.json(200 if duplicate else 201, {"alert": alert, "duplicate": duplicate})


def _list(handler, router, registry):
    if not _authorized(handler, registry):
        handler.json(401, {"error": READ_AUTH_ERROR})
        return
    router.pump()
    handler.json(200, {"alerts": router.list()})


def _ack(handler, router, registry, alert_id):
    if not _authorized(handler, registry):
        handler.json(401, {"error": READ_AUTH_ERROR})
        return
    try:
        router.ack(alert_id)
    except UnknownAlert:
        handler.json(404, {"error": f"No notification with id {alert_id!r}."})
        return
    handler.json(200, {"acked": alert_id})


def route(handler, match):
    """Serve ``/api/notifications`` routes; every handled request leaves with a response.

    Ingesting binds to the producing app's credential and its ``notify`` role, so no
    app can post for another and the operator session alone cannot ingest. Reads and
    acks accept the session or any registered credential.
    """
    router = handler.server.notification_router
    registry = handler.server.app_registry
    events = match[1]      # "/events" when the path addressed ingestion
    alert_id = match[2]    # the event id when the path addressed an ack
    method = handler.command
    try:
        if events is not None and alert_id is None:
            if method == "POST":
                _ingest(handler, router, registry)
            else:
                _method_not_allowed(handler, "POST /api/notifications/events")
            return
        if events is None and alert_id is None:
            if method == "GET":
                _list(handler, router, registry)
            else:
                _method_not_allowed(handler, "GET /api/notifications")
            return
        if method == "POST":
            _ack(handler, router, registry, alert_id)
        else:
            _method_not_allowed(handler, f"POST /api/notifications/{alert_id}/ack")
    except UnknownAlert as error:
        handler.json(404, {"error": f"No notification with id {error.alert_id!r}."})
    except UnknownApp as error:
        handler.json(404, {"error": f"No registered application with id {error.app_id!r}."})
    except CredentialMismatch as error:
        handler.json(403, {"error": "The app credential does not match this registration."})
    except NotEnrolled as error:
        handler.json(403, {"error": f"No operator enrolment for id {error.app_id!r}."})
    except UnboundEnrollment as error:
        handler.json(403, {"error": f"The enrolment for {error.app_id!r} carries no approved credential; re-approve it."})
    except RoleRequired as error:
        handler.json(403, {"error": f"The enrolment for {error.app_id!r} does not grant the {error.role} role."})
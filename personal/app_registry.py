"""The Control Room application registry: explicit registration for optional apps.

Mercury, Hygieia and any other optional application announce themselves over
loopback HTTP with a credential of their own. An enrolment decides which ids an
installation accepts at all: only the operator authorises one, binding an exact
application id to its permitted roles and to one secret credential issued with
the approval, before any app may claim that id. The registry keeps three planes
apart:

* an **enrolment** — the operator's approval of exactly one application id, its
  fixed set of roles (``metadata``, ``availability``, ``notify``) and one issued
  credential. It persists in ``app_registry.json`` under the data root until the
  id is deregistered, revoked or the file is removed;
* a **registration** — the app's identity, published metadata and capabilities.
  Claiming an id requires its active enrolment and presents the credential issued
  with it; the registration inherits that verifier, but only an active enrolment
  ever answers a credential: revocation leaves the registration listed while
  every credential fails closed until fresh approval arrives. It persists until
  the app deregisters or the file is removed;
* **availability** — a live report that expires. Once the last report is older
  than the app's TTL every read reports it expired; the registration itself
  stays listed until it is deregistered. Availability is derived from stored
  timestamps at read time, so a restart re-derives the same picture with no
  background work and no scan of filesystems or processes.

Roles never come from what an app claims about itself: ``kind`` and
``capabilities`` are published metadata that grant nothing. Every write is bound
to the credential presented with it and to the roles the operator's enrolment
grants; a registered app cannot update, report for or deregister another app's
registration, and only a salted hash of the secret is stored — never the secret
itself. A normal shutdown reports offline and keeps its registration through
restarts; deregistration is reserved for an explicit removal, and re-enrolment
after removal requires fresh operator approval with a new credential. The
registry bridges nothing: an endpoint URL may not carry userinfo, no application
bridge secrets pass through it, and registration grants no memory access and
changes no active Mycelium store, core card or workspace grant.

Authentication for these routes differs from the browser session gate in
``host.dispatch``: app clients present ``X-App-Id`` and ``X-App-Secret``
headers; reads additionally accept the operator session cookie; enrolment
management requires the operator session alone.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from memories import InputError, clean_text

FILE_NAME = "app_registry.json"
VERSION = 1

DEFAULT_TTL_SECONDS = 60
MIN_TTL_SECONDS = 5
MAX_TTL_SECONDS = 3600
MAX_CAPABILITIES = 64
MAX_CAPABILITY_BYTES = 128
MAX_NAME_BYTES = 128
MAX_REASON_BYTES = 256
MAX_ENDPOINT_BYTES = 512

APP_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
KIND_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
CAPABILITY_PATTERN = re.compile(r"[a-z0-9][a-z0-9._:-]{0,127}")
SECRET_PATTERN = re.compile(r"[\x21-\x7e]{8,256}")

WRITE_AUTH_ERROR = ("Send the X-App-Id and X-App-Secret headers with this "
                    "installation's registered application credential.")
READ_AUTH_ERROR = "Sign in to Control Room, or send registered X-App-Id and X-App-Secret credentials."

ROLES = ("metadata", "availability", "notify")


class UnknownApp(Exception):
    """No registration carries this application id."""

    def __init__(self, app_id):
        super().__init__(app_id)
        self.app_id = app_id


class CredentialMismatch(Exception):
    """The presented secret does not match the credential registered for the app."""

    def __init__(self, app_id):
        super().__init__(app_id)
        self.app_id = app_id


class NotEnrolled(Exception):
    """No active enrolment carries this application id."""

    def __init__(self, app_id):
        super().__init__(app_id)
        self.app_id = app_id


class UnboundEnrollment(Exception):
    """An active enrolment carries no approved credential; reads and writes fail closed."""

    def __init__(self, app_id):
        super().__init__(app_id)
        self.app_id = app_id


class RoleRequired(Exception):
    """The app's enrolment does not grant the role this operation needs."""

    def __init__(self, app_id, role):
        super().__init__(f"{app_id}: {role}")
        self.app_id = app_id
        self.role = role


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _parse_iso(text):
    return datetime.fromisoformat(text).timestamp()


def _hash(salt_hex, secret):
    return hmac.new(bytes.fromhex(salt_hex), secret.encode("utf-8"), hashlib.sha256).hexdigest()


def _credential_matches(enrollment, secret):
    """Whether ``secret`` matches the credential bound to an enrolment record."""
    return hmac.compare_digest(_hash(enrollment["credentialSalt"], secret), enrollment["credentialHash"])


def _clean_app_id(app_id):
    if not isinstance(app_id, str) or not APP_ID_PATTERN.fullmatch(app_id):
        raise InputError("An application id starts lowercase and may contain a-z, 0-9, dots, "
                         "underscores and hyphens, at most 64 characters.")
    return app_id


def _clean_secret(secret):
    if not isinstance(secret, str) or not SECRET_PATTERN.fullmatch(secret):
        raise InputError("The application secret must be 8-256 printable ASCII characters with no spaces.")
    return secret


def _clean_kind(kind):
    if not isinstance(kind, str) or not KIND_PATTERN.fullmatch(kind):
        raise InputError("A kind is a lowercase slug of at most 64 characters: a-z, 0-9, underscores and hyphens.")
    return kind


def _clean_capabilities(capabilities):
    if not isinstance(capabilities, (list, tuple)):
        raise InputError("Send capabilities as a list of strings.")
    if len(capabilities) > MAX_CAPABILITIES:
        raise InputError(f"At most {MAX_CAPABILITIES} capabilities may be reported.")
    cleaned = []
    for item in capabilities:
        if not isinstance(item, str) or not CAPABILITY_PATTERN.fullmatch(item):
            raise InputError("A capability is a lowercase slug of at most 128 characters: "
                             "a-z, 0-9, dots, underscores, colons and hyphens.")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def _clean_endpoint(endpoint):
    if endpoint is None:
        return None
    if not isinstance(endpoint, str):
        raise InputError("An endpoint must be an absolute http(s) URL or null.")
    if len(endpoint.encode("utf-8")) > MAX_ENDPOINT_BYTES:
        raise InputError(f"An endpoint may contain at most {MAX_ENDPOINT_BYTES} UTF-8 bytes.")
    target = urlsplit(endpoint)
    if target.scheme not in {"http", "https"} or not target.hostname:
        raise InputError("An endpoint must be an absolute http(s) URL with a host.")
    if "@" in target.netloc:
        raise InputError("Send no credentials inside the endpoint URL; bridge secrets stay with the app.")
    return endpoint


def _clean_ttl(ttl_seconds):
    if type(ttl_seconds) is not int or not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise InputError(f"An availability TTL is an integer from {MIN_TTL_SECONDS} to {MAX_TTL_SECONDS} seconds.")
    return ttl_seconds


def _clean_reason(reason):
    if reason is None:
        return None
    return clean_text(reason, label="Reason", max_bytes=MAX_REASON_BYTES)


_RECORD_KEYS = {"id", "name", "kind", "capabilities", "endpoint", "secretSalt", "secretHash",
                "ttlSeconds", "registeredAt", "updatedAt", "reportedAt", "available", "offlineReason"}


def _check_record(app_id, record):
    """Structural validation of a stored entry; anything else fails startup loudly."""
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has unexpected fields.")
    if record["id"] != app_id:
        raise ValueError(f"{FILE_NAME} entry for {app_id!r} carries id {record['id']!r}.")
    capabilities = record["capabilities"]
    if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has malformed capabilities.")
    for key in ("name", "kind"):
        if not isinstance(record[key], str):
            raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed {key}.")
    endpoint = record["endpoint"]
    if endpoint is not None and not isinstance(endpoint, str):
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed endpoint.")
    if type(record["ttlSeconds"]) is not int:
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed availability TTL.")
    available = record["available"]
    if available is not None and type(available) is not bool:
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed availability report.")
    reported_at = record["reportedAt"]
    if (reported_at is None) != (available is None):
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has a half-written availability report.")
    for key in ("registeredAt", "updatedAt"):
        value = record[key]
        if not isinstance(value, str):
            raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed {key}.")
        datetime.fromisoformat(value)  # raises ValueError when malformed
    if reported_at is not None:
        if not isinstance(reported_at, str):
            raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed reportedAt.")
        datetime.fromisoformat(reported_at)
    reason = record["offlineReason"]
    if reason is not None and not isinstance(reason, str):
        raise ValueError(f"{FILE_NAME} entry {app_id!r} has a malformed offline reason.")
    return record


_ENROLLMENT_KEYS = {"id", "roles", "approvedAt", "updatedAt"}
_CREDENTIAL_KEYS = {"credentialSalt", "credentialHash"}  # optional pair bound at approval; both or neither


def _clean_roles(roles):
    if not isinstance(roles, (list, tuple)):
        raise InputError("Send roles as a list of strings.")
    cleaned = []
    for item in roles:
        if not isinstance(item, str) or item not in ROLES:
            raise InputError(f"Each role is one of: {', '.join(ROLES)}.")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def _check_enrollment(app_id, record):
    """Structural validation of a stored enrolment; anything else fails startup loudly."""
    if not isinstance(record, dict) or set(record) not in (_ENROLLMENT_KEYS, _ENROLLMENT_KEYS | _CREDENTIAL_KEYS):
        raise ValueError(f"{FILE_NAME} enrolment {app_id!r} has unexpected fields.")
    if record["id"] != app_id:
        raise ValueError(f"{FILE_NAME} enrolment for {app_id!r} carries id {record['id']!r}.")
    roles = record["roles"]
    if not isinstance(roles, list) or any(not isinstance(item, str) or item not in ROLES for item in roles):
        raise ValueError(f"{FILE_NAME} enrolment {app_id!r} has malformed roles.")
    if len(set(roles)) != len(roles):
        raise ValueError(f"{FILE_NAME} enrolment {app_id!r} repeats a role.")
    for key in ("approvedAt", "updatedAt"):
        value = record[key]
        if not isinstance(value, str):
            raise ValueError(f"{FILE_NAME} enrolment {app_id!r} has a malformed {key}.")
        datetime.fromisoformat(value)  # raises ValueError when malformed
    if "credentialSalt" in record:
        salt = record["credentialSalt"]
        digest = record["credentialHash"]
        if not isinstance(salt, str) or not re.fullmatch(r"[0-9a-f]{32}", salt):
            raise ValueError(f"{FILE_NAME} enrolment {app_id!r} has a malformed credential salt.")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"{FILE_NAME} enrolment {app_id!r} has a malformed credential hash.")
    return record


def _status(record, now):
    """Live availability derived from timestamps; expired beats every other state."""
    if record["reportedAt"] is None:
        return "unreported"
    if now - _parse_iso(record["reportedAt"]) > record["ttlSeconds"]:
        return "expired"
    return "available" if record["available"] else "offline"


_UNSET = object()  # An optional register() field absent from the call; distinct from an explicit value.


class AppRegistry:
    """Persistent enrolments and registrations plus expiring availability reports.

    ``now`` defaults to ``time.time``; tests inject a fixed clock. Enrolments
    and registrations survive restarts inside ``app_registry.json``;
    availability never does — it is recomputed from stored timestamps on every
    read, so a host that restarted mid-outage reports the same expired state
    its peers saw before the restart.
    """

    def __init__(self, root, now=None):
        self._path = Path(root) / FILE_NAME
        self._now = now or time.time
        self._lock = threading.RLock()
        with self._lock:
            self._apps, self._enrollments = self._load()

    # ---- persistence -------------------------------------------------------

    def _load(self):
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}, {}
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("apps"), dict):
            raise ValueError(f"{FILE_NAME} is not a valid application registry.")
        apps = {}
        for app_id, record in data["apps"].items():
            apps[app_id] = _check_record(app_id, record)
        raw_enrollments = data.get("enrollments", {})
        if not isinstance(raw_enrollments, dict):
            raise ValueError(f"{FILE_NAME} enrolments are not a mapping of app ids.")
        enrollments = {}
        for app_id, record in raw_enrollments.items():
            if not APP_ID_PATTERN.fullmatch(app_id):
                raise ValueError(f"{FILE_NAME} enrolment key {app_id!r} is not a valid application id.")
            enrollments[app_id] = _check_enrollment(app_id, record)
        return apps, enrollments

    def _save(self):
        text = json.dumps({"version": VERSION, "apps": self._apps, "enrollments": self._enrollments},
                          indent=2, sort_keys=True) + "\n"
        temporary = self._path.with_name(self._path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, self._path)

    # ---- reads -------------------------------------------------------------

    def _public(self, app_id):
        record = self._apps[app_id]
        status = _status(record, self._now())
        reported_at = record["reportedAt"]
        enrollment = self._enrollments.get(app_id)
        return {
            "id": app_id,
            "name": record["name"],
            "kind": record["kind"],
            "roles": list(enrollment["roles"]) if enrollment else [],
            "capabilities": list(record["capabilities"]),
            "endpoint": record["endpoint"],
            "status": status,
            "available": status == "available",
            "registeredAt": record["registeredAt"],
            "updatedAt": record["updatedAt"],
            "reportedAt": reported_at,
            "expiresAt": _iso(_parse_iso(reported_at) + record["ttlSeconds"]) if reported_at else None,
            "availabilityTtlSeconds": record["ttlSeconds"],
            "offlineReason": record["offlineReason"] if not record["available"] else None,
        }

    def list(self):
        with self._lock:
            return [self._public(app_id) for app_id in sorted(self._apps)]

    def get(self, app_id):
        _clean_app_id(app_id)
        with self._lock:
            if app_id not in self._apps:
                raise UnknownApp(app_id)
            return self._public(app_id)

    # ---- mutations ---------------------------------------------------------

    def _authenticate(self, app_id, secret):
        """Match the presented secret against the authoritative credential.

        The enrolment is the only authority: its bound credential answers reads,
        updates and self-removal alike, so a credential from an older approval
        generation is stale. With no active enrolment — revoked, spent or never
        issued — every credential fails closed with ``NotEnrolled`` until fresh
        operator approval arrives; the registration's copied verifier never
        answers on its own. An unbound legacy enrolment fails closed too, until
        fresh approval issues a credential.
        """
        _clean_app_id(app_id)
        secret = _clean_secret(secret)
        record = self._apps.get(app_id)
        if record is None:
            raise UnknownApp(app_id)
        enrollment = self._enrollments.get(app_id)
        if enrollment is None:
            raise NotEnrolled(app_id)
        if "credentialSalt" not in enrollment:
            raise UnboundEnrollment(app_id)
        if not _credential_matches(enrollment, secret):
            raise CredentialMismatch(app_id)
        return record

    def register(self, app_id, secret, *, name, kind, capabilities=_UNSET, endpoint=_UNSET,
                 ttl_seconds=_UNSET):
        """Create or refresh a registration. Returns ``(public_record, created)``.

        Creation requires an active operator enrolment granting the ``metadata``
        role and presenting the credential issued with that approval; the new
        registration inherits the approved verifier, so the credential cannot be
        re-chosen here. An update presents the bound credential too; a credential
        from an older approval generation is stale and refused. Omitted optional
        fields keep their registered value, so re-registration never touches
        the availability plane nor silently changes the TTL window — an app
        reports liveness through ``report_availability``, not by re-registering.
        On creation an omitted capabilities/endpoint/ttlSeconds means empty /
        none / the default TTL.
        """
        _clean_app_id(app_id)
        name = clean_text(name, label="Application name", max_bytes=MAX_NAME_BYTES)
        kind = _clean_kind(kind)
        secret = _clean_secret(secret)
        with self._lock:
            self._require_role_locked(app_id, "metadata")
            existing = self._apps.get(app_id)
            now_iso = _iso(self._now())
            if existing is not None:
                self._authenticate(app_id, secret)  # the bound credential is authoritative here too
                if capabilities is not _UNSET:
                    existing["capabilities"] = _clean_capabilities(capabilities)
                if endpoint is not _UNSET:
                    existing["endpoint"] = _clean_endpoint(endpoint)
                if ttl_seconds is not _UNSET:
                    existing["ttlSeconds"] = _clean_ttl(ttl_seconds)
                existing.update(name=name, kind=kind, updatedAt=now_iso)
                self._save()
                return self._public(app_id), False
            caps = [] if capabilities is _UNSET else _clean_capabilities(capabilities)
            ep = None if endpoint is _UNSET else _clean_endpoint(endpoint)
            ttl = DEFAULT_TTL_SECONDS if ttl_seconds is _UNSET else _clean_ttl(ttl_seconds)
            enrollment = self._enrollments[app_id]  # _require_role_locked proved it exists above
            if "credentialSalt" not in enrollment:
                raise UnboundEnrollment(app_id)
            if not _credential_matches(enrollment, secret):
                raise CredentialMismatch(app_id)
            self._apps[app_id] = {
                "id": app_id, "name": name, "kind": kind, "capabilities": caps,
                "endpoint": ep, "secretSalt": enrollment["credentialSalt"],
                "secretHash": enrollment["credentialHash"],
                "ttlSeconds": ttl, "registeredAt": now_iso, "updatedAt": now_iso,
                "reportedAt": None, "available": None, "offlineReason": None,
            }
            self._save()
            return self._public(app_id), True

    def report_capabilities(self, app_id, secret, capabilities):
        """Replace the reported capability list; availability is untouched."""
        caps = _clean_capabilities(capabilities)
        with self._lock:
            record = self._authenticate(app_id, secret)
            self._require_role_locked(app_id, "metadata")
            record["capabilities"] = caps
            record["updatedAt"] = _iso(self._now())
            self._save()
            return self._public(app_id)

    def report_availability(self, app_id, secret, available, reason=None):
        """Record a live availability report; it expires after the registration's TTL."""
        if type(available) is not bool:
            raise InputError("Send available as true or false.")
        reason = _clean_reason(reason)
        with self._lock:
            record = self._authenticate(app_id, secret)
            self._require_role_locked(app_id, "availability")
            now_iso = _iso(self._now())
            record["available"] = available
            record["reportedAt"] = now_iso
            record["offlineReason"] = reason if not available else None
            record["updatedAt"] = now_iso
            self._save()
            return self._public(app_id)

    def deregister(self, app_id, secret):
        """Explicitly remove the registration and spend its approval.

        Reserved for removing an app entirely: deregistration removes both the
        registration and its enrolment, so reclaiming the id demands fresh
        operator approval with a newly issued credential — the old secret is
        stale by construction. A normal shutdown does not deregister; it reports
        offline and its registration persists through restarts.
        """
        with self._lock:
            self._authenticate(app_id, secret)
            del self._apps[app_id]
            self._enrollments.pop(app_id, None)  # removal spends the approval
            self._save()

    def _require_role_locked(self, app_id, role):
        """Enrolment check under the registry lock; kind and capabilities grant nothing."""
        enrollment = self._enrollments.get(app_id)
        if enrollment is None:
            raise NotEnrolled(app_id)
        if role not in enrollment["roles"]:
            raise RoleRequired(app_id, role)

    # ---- enrolments (operator plane) -----------------------------------------

    def enroll(self, app_id, roles):
        """Authorise an exact application id for the given fixed roles.

        Operator-only (enforced at the HTTP layer). A fresh approval — or a
        re-approval of a legacy enrolment carrying no credential — issues one
        secret credential and returns ``(public_record, issued_secret)``;
        ``issued_secret`` is ``None`` unless this call bound a credential.
        Re-enrolling an already bound id replaces its role set and keeps the
        approval time and the existing verifier. Revoking the enrolment leaves
        any registration inert until fresh approval arrives, so re-enrolment
        after removal is always a new operator decision with a new credential.
        """
        _clean_app_id(app_id)
        roles = _clean_roles(roles)
        with self._lock:
            now_iso = _iso(self._now())
            existing = self._enrollments.get(app_id)
            record = {"id": app_id, "roles": roles,
                      "approvedAt": existing["approvedAt"] if existing else now_iso,
                      "updatedAt": now_iso}
            issued = None
            if existing is not None and "credentialSalt" in existing:
                record["credentialSalt"] = existing["credentialSalt"]
                record["credentialHash"] = existing["credentialHash"]
            else:
                secret = secrets.token_urlsafe(32)
                salt = secrets.token_hex(16)
                record["credentialSalt"] = salt
                record["credentialHash"] = _hash(salt, secret)
                issued = secret
            self._enrollments[app_id] = record
            self._save()
            return self.enrollment(app_id), issued

    def enrollment(self, app_id):
        """The public record of one enrolment; ``None`` when the id is not enrolled."""
        with self._lock:
            record = self._enrollments.get(app_id)
            if record is None:
                return None
            return {"id": record["id"], "roles": list(record["roles"]),
                    "approvedAt": record["approvedAt"], "updatedAt": record["updatedAt"],
                    "credentialBound": "credentialSalt" in record}

    def revoke(self, app_id):
        """Explicitly remove an enrolment; the id may no longer register or report."""
        with self._lock:
            if app_id not in self._enrollments:
                raise UnknownApp(app_id)
            del self._enrollments[app_id]
            self._save()

    def enrolled(self, app_id):
        """Whether the operator has an active enrolment for this exact id."""
        with self._lock:
            return app_id in self._enrollments

    def has_role(self, app_id, role):
        """Whether the app's enrolment grants a fixed role; False when unenrolled."""
        with self._lock:
            enrollment = self._enrollments.get(app_id)
            return enrollment is not None and role in enrollment["roles"]

    def enrollments(self):
        """Every enrolment, sorted by id."""
        with self._lock:
            return [self.enrollment(app_id) for app_id in sorted(self._enrollments)]


# ---- HTTP surface ----------------------------------------------------------


def _credentials(handler):
    """Read the X-App-Id / X-App-Secret pair; ``None`` when neither header was sent."""
    app_id = handler.headers.get("X-App-Id")
    secret = handler.headers.get("X-App-Secret")
    if app_id is None and secret is None:
        return None
    if app_id is None or secret is None:
        raise InputError("Send both X-App-Id and X-App-Secret headers.")
    _clean_app_id(app_id)
    _clean_secret(secret)
    return app_id, secret


def _authorized(handler, registry):
    """The operator session, or an app credential whose enrolment is active and bound."""
    if handler.authenticated():
        return True
    credentials = _credentials(handler)
    if credentials is None:
        return False
    try:
        registry._authenticate(*credentials)
    except (UnknownApp, CredentialMismatch, NotEnrolled, UnboundEnrollment):
        return False
    return True


def _method_not_allowed(handler, allowed):
    handler.json(405, {"error": f"Use {allowed} for this request."})


def _list(handler, registry):
    if not _authorized(handler, registry):
        handler.json(401, {"error": READ_AUTH_ERROR})
        return
    handler.json(200, {"apps": registry.list()})


def _detail(handler, registry, app_id):
    if not _authorized(handler, registry):
        handler.json(401, {"error": READ_AUTH_ERROR})
        return
    handler.json(200, {"app": registry.get(app_id)})


def _register(handler, registry):
    credentials = _credentials(handler)
    if credentials is None:
        handler.json(401, {"error": WRITE_AUTH_ERROR})
        return
    app_id, secret = credentials
    payload = handler.body(("name", "kind"), ("capabilities", "endpoint", "ttlSeconds"))
    fields = {"name": payload["name"], "kind": payload["kind"]}
    if "capabilities" in payload:
        fields["capabilities"] = payload["capabilities"]
    if "endpoint" in payload:
        fields["endpoint"] = payload["endpoint"]
    if "ttlSeconds" in payload:
        fields["ttl_seconds"] = payload["ttlSeconds"]
    app, created = registry.register(app_id, secret, **fields)
    handler.json(201 if created else 200, {"app": app})


def _scoped_credential(handler, registry, app_id):
    """The secret for the application this request addresses, or a sent response."""
    credentials = _credentials(handler)
    if credentials is None:
        handler.json(401, {"error": WRITE_AUTH_ERROR})
        return None
    _, secret = credentials
    registry._authenticate(app_id, secret)  # UnknownApp, CredentialMismatch and UnboundEnrollment surface via route()
    return secret


def _deregister(handler, registry, app_id):
    secret = _scoped_credential(handler, registry, app_id)
    if secret is None:
        return
    if handler.headers.get("Content-Length") is None and not handler.headers.get("Transfer-Encoding"):
        pass  # a bodyless DELETE carries its credential in the headers alone
    else:
        handler.body((), ())
    registry.deregister(app_id, secret)
    handler.json(200, {"deregistered": app_id})


def _report(handler, registry, app_id, action):
    secret = _scoped_credential(handler, registry, app_id)
    if secret is None:
        return
    if action == "capabilities":
        payload = handler.body(("capabilities",), ())
        app = registry.report_capabilities(app_id, secret, payload["capabilities"])
    else:
        payload = handler.body(("available",), ("reason",))
        app = registry.report_availability(app_id, secret, payload["available"], payload.get("reason"))
    handler.json(200, {"app": app})


def route(handler, match, target):
    """Serve ``/api/apps`` routes; every handled request leaves with a response.

    Reads accept the operator session or any registered credential; writes must
    present the credential of the application they address, so one app cannot
    impersonate, update or deregister another. Every write also requires an
    active operator enrolment for the addressed id granting the role the
    operation needs; ``enroll_route`` serves the approval plane itself.
    """
    registry = handler.server.app_registry
    app_id = match[1]
    action = match[2]
    method = handler.command
    try:
        if app_id is None and action is None:
            if method == "GET":
                _list(handler, registry)
            elif method == "POST":
                _register(handler, registry)
            else:
                _method_not_allowed(handler, "GET or POST /api/apps")
            return
        if app_id is not None and action is None:
            if method == "GET":
                _detail(handler, registry, app_id)
            elif method == "DELETE":
                _deregister(handler, registry, app_id)
            else:
                _method_not_allowed(handler, f"GET or DELETE /api/apps/{app_id}")
            return
        if action in ("capabilities", "availability") and method == "POST":
            _report(handler, registry, app_id, action)
            return
        _method_not_allowed(handler, f"POST /api/apps/{app_id}/{action}")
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


def _operator(handler):
    """The operator session alone; app credentials never manage enrolments."""
    if handler.authenticated():
        return True
    handler.json(401, {"error": "Sign in to Control Room to manage enrolments."})
    return False


def enroll_route(handler, match):
    """Serve ``/api/enrollments`` routes; every handled request leaves with a response.

    Enrolments are the operator plane: only an authenticated session lists,
    creates or revokes them, so an app can never approve its own id or roles.
    Re-enrolling an already bound id replaces its role set and keeps the issued
    credential; a fresh or legacy-unbound approval issues one credential, returned
    once in the response body. Revoking leaves any registration inert until
    fresh approval arrives.
    """
    registry = handler.server.app_registry
    app_id = match[1]
    method = handler.command
    if not _operator(handler):
        return
    if app_id is None:
        if method == "GET":
            handler.json(200, {"enrollments": registry.enrollments()})
        elif method == "POST":
            payload = handler.body(("id", "roles"), ())
            created = not registry.enrolled(payload["id"])
            enrollment, issued = registry.enroll(payload["id"], payload["roles"])
            body = {"enrollment": enrollment}
            if issued is not None:
                body["secret"] = issued  # the one-time plaintext; never returned again
            handler.json(201 if created else 200, body)
        else:
            _method_not_allowed(handler, "GET or POST /api/enrollments")
        return
    if method == "GET":
        enrollment = registry.enrollment(app_id)
        if enrollment is None:
            handler.json(404, {"error": f"No enrolment for id {app_id!r}."})
        else:
            handler.json(200, {"enrollment": enrollment})
    elif method == "DELETE":
        if handler.headers.get("Content-Length") or handler.headers.get("Transfer-Encoding"):
            handler.body((), ())  # consume any sent body before answering
        try:
            registry.revoke(app_id)
        except UnknownApp:
            handler.json(404, {"error": f"No enrolment for id {app_id!r}."})
        else:
            handler.json(200, {"revoked": app_id})
    else:
        _method_not_allowed(handler, f"GET or DELETE /api/enrollments/{app_id}")
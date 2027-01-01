"""Explicit registration for optional apps: enrolment, semantics, persistence and HTTP.

The operator enrols exact application ids with a fixed set of roles before any
app may claim one; ``kind`` and ``capabilities`` are published metadata that
grant nothing. Registrations persist until an app deregisters or the file is
removed; availability reports expire against the registered TTL and are
recomputed from stored timestamps at read time, so a restarted host derives the
same picture its peers saw before it went down. Every write binds to the credential
the operator's enrolment issued for that exact id: one app cannot update, report for
or deregister another, and the credential of a spent approval is stale. Reads
additionally accept the operator session, and enrolments are managed by the session
alone. Registration changes no memory store and grants no memory access.

Run with PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests.
"""

import hashlib
import hmac
import http.client
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace

from http.server import ThreadingHTTPServer

from app_registry import (DEFAULT_TTL_SECONDS, FILE_NAME, ROLES, AppRegistry,
                          CredentialMismatch, NotEnrolled, RoleRequired, UnboundEnrollment,
                          UnknownApp)
from host import Handler
from memories import InputError

BASE = 1_700_000_000.0
SECRET = "correct-horse-battery"
OTHER_SECRET = "a-different-secret-9"


class Clock:
    """A fixed clock the tests advance by hand; injected into AppRegistry."""

    def __init__(self, start=BASE):
        self.value = start

    def __call__(self):
        return self.value


def iso(seconds):
    """The registry's own timestamp format, for asserting approval times."""
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def stored_record(**overrides):
    """One valid stored registration, for corrupt-store fixtures."""
    record = {
        "id": "app", "name": "App", "kind": "assistant", "capabilities": ["chat"],
        "endpoint": None, "secretSalt": "ab" * 16, "secretHash": "cd" * 32,
        "ttlSeconds": 60, "registeredAt": "2026-01-01T00:00:00+00:00",
        "updatedAt": "2026-01-01T00:00:00+00:00", "reportedAt": None,
        "available": None, "offlineReason": None,
    }
    record.update(overrides)
    return record


def stored_enrollment(**overrides):
    """One valid stored enrolment, for corrupt-store fixtures."""
    record = {
        "id": "app", "roles": list(ROLES),
        "approvedAt": "2026-01-01T00:00:00+00:00", "updatedAt": "2026-01-01T00:00:00+00:00",
    }
    record.update(overrides)
    return record


class RegistrySemantics(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.registry = AppRegistry(self.root, now=self.clock)
        self.secrets = {}

    def enroll(self, app_id="mercury", roles=ROLES):
        """The operator approves an exact id; every registration helper does this.

        A fresh approval — or one over a legacy enrolment carrying no credential —
        issues the secret that id must present from then on; it is captured here so
        the helpers below never have to name it.
        """
        record, issued = self.registry.enroll(app_id, list(roles))
        if issued is not None:
            self.secrets[app_id] = issued
        return record

    def register(self, app_id="mercury", secret=None, **overrides):
        fields = {"name": "Mercury", "kind": "assistant"}
        fields.update(overrides)
        self.enroll(app_id)  # an id with no active enrolment may not claim itself
        credential = self.secrets.get(app_id, SECRET) if secret is None else secret
        return self.registry.register(app_id, credential, **fields)

    def reload(self):
        """A fresh registry over the same root: exactly what a restart does."""
        return AppRegistry(self.root, now=self.clock)

    def test_registration_persists_a_hashed_secret_only(self):
        app, created = self.register()
        issued = self.secrets["mercury"]               # the credential the approval issued
        self.assertTrue(created)
        self.assertEqual(app["id"], "mercury")
        self.assertEqual(app["status"], "unreported")
        self.assertFalse(app["available"])
        self.assertIsNone(app["reportedAt"])
        self.assertIsNone(app["expiresAt"])
        self.assertEqual(app["availabilityTtlSeconds"], DEFAULT_TTL_SECONDS)
        for key in ("secretSalt", "secretHash"):
            self.assertNotIn(key, app)
        raw = (self.root / FILE_NAME).read_text(encoding="utf-8")
        self.assertNotIn(issued, raw)                   # the plaintext never reaches disk
        record = json.loads(raw)["apps"]["mercury"]
        self.assertEqual(record["secretHash"],
                         hmac.new(bytes.fromhex(record["secretSalt"]), issued.encode("utf-8"),
                                  hashlib.sha256).hexdigest())

    def test_restart_reloads_registrations_and_recomputes_availability(self):
        self.register()
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        registered_at = self.registry.get("mercury")["registeredAt"]
        self.clock.value += 30  # within the default TTL of 60
        restarted = self.reload()
        app = restarted.get("mercury")
        self.assertEqual(app["status"], "available")
        self.assertEqual(app["registeredAt"], registered_at)
        self.clock.value += 61  # now past the TTL
        app = self.reload().get("mercury")
        self.assertEqual(app["status"], "expired")
        self.assertFalse(app["available"])
        self.assertIsNotNone(app["reportedAt"])  # the report itself survives

    def test_reregistration_requires_the_own_secret_and_keeps_availability(self):
        self.register(name="Old name", ttl_seconds=60)
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        reported_at = self.registry.get("mercury")["reportedAt"]
        registered_at = self.registry.get("mercury")["registeredAt"]
        self.clock.value += 30
        with self.assertRaises(CredentialMismatch):
            self.register(secret=OTHER_SECRET, name="Impersonated")
        untouched = self.registry.get("mercury")
        self.assertEqual(untouched["name"], "Old name")
        self.assertEqual(untouched["status"], "available")  # the refusal changed nothing
        app, created = self.register(name="New name")
        self.assertFalse(created)
        updated = self.registry.get("mercury")
        self.assertEqual(updated["name"], "New name")
        self.assertEqual(updated["registeredAt"], registered_at)
        self.assertGreater(updated["updatedAt"], registered_at)
        self.assertEqual(updated["reportedAt"], reported_at)  # the plane is untouched
        self.clock.value += 61
        self.assertEqual(self.registry.get("mercury")["status"], "expired")
        # Re-registering is not a heartbeat: expiry still fires on the old report.

    def test_availability_status_semantics(self):
        self.register(ttl_seconds=5)
        unreported = self.registry.get("mercury")
        self.assertEqual(unreported["status"], "unreported")
        self.assertFalse(unreported["available"])
        self.assertIsNone(unreported["offlineReason"])

        self.clock.value += 10
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        self.assertEqual(self.registry.get("mercury")["status"], "available")
        self.clock.value += 5  # exactly at the TTL: still live (expiry is strict)
        self.assertEqual(self.registry.get("mercury")["status"], "available")
        self.clock.value += 1
        expired = self.registry.get("mercury")
        self.assertEqual(expired["status"], "expired")
        self.assertFalse(expired["available"])

        self.registry.report_availability("mercury", self.secrets["mercury"], False, reason="maintenance")
        offline = self.registry.get("mercury")
        self.assertEqual(offline["status"], "offline")
        self.assertFalse(offline["available"])
        self.assertEqual(offline["offlineReason"], "maintenance")
        self.clock.value += 6
        stale = self.registry.get("mercury")
        self.assertEqual(stale["status"], "expired")  # expiry beats offline too
        self.assertEqual(stale["offlineReason"], "maintenance")
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        self.assertIsNone(self.registry.get("mercury")["offlineReason"])

    def test_one_app_cannot_act_for_another(self):
        self.register(app_id="app-a", name="Alpha")
        self.register(app_id="app-b", name="Beta")
        self.assertEqual([entry["id"] for entry in self.registry.list()], ["app-a", "app-b"])
        with self.assertRaises(CredentialMismatch):
            self.registry.report_availability("app-a", self.secrets["app-b"], True)
        self.assertIsNone(self.registry.get("app-a")["reportedAt"])  # untouched
        with self.assertRaises(CredentialMismatch):
            self.registry.report_capabilities("app-a", self.secrets["app-b"], ["snooping"])
        self.assertEqual(self.registry.get("app-a")["capabilities"], [])
        with self.assertRaises(CredentialMismatch):
            self.registry.deregister("app-a", self.secrets["app-b"])
        self.assertIn("app-a", {entry["id"] for entry in self.registry.list()})
        with self.assertRaises(UnknownApp):
            self.registry.report_availability("ghost", SECRET, True)

    def test_deregister_removes_only_its_target_and_the_id_stays_reclaimable(self):
        self.register(app_id="app-a", name="Alpha")
        self.register(app_id="app-b", name="Beta")
        self.registry.report_availability("app-a", self.secrets["app-a"], True)
        self.registry.deregister("app-a", self.secrets["app-a"])
        remaining = self.registry.list()
        self.assertEqual([entry["id"] for entry in remaining], ["app-b"])
        with self.assertRaises(UnknownApp):
            self.registry.get("app-a")
        app, created = self.register(app_id="app-a", name="Alpha again")
        self.assertTrue(created)
        self.assertEqual(app["status"], "unreported")  # its availability plane went with it
        self.assertEqual(self.registry.get("app-b")["name"], "Beta")

    def test_capabilities_replace_dedupe_and_leave_availability_alone(self):
        self.register(capabilities=["chat", "memory"])
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        reported_at = self.registry.get("mercury")["reportedAt"]
        app = self.registry.report_capabilities("mercury", self.secrets["mercury"], ["search", "search", "notes"])
        self.assertEqual(app["capabilities"], ["search", "notes"])
        self.assertEqual(app["status"], "available")
        self.assertEqual(app["reportedAt"], reported_at)
        emptied = self.registry.report_capabilities("mercury", self.secrets["mercury"], [])
        self.assertEqual(emptied["capabilities"], [])

    def test_malformed_inputs_are_refused(self):
        cases = [
            ("id uppercase", dict(app_id="Mercury")),
            ("id empty", dict(app_id="")),
            ("id leading dash", dict(app_id="-lead")),
            ("id too long", dict(app_id="a" * 65)),
            ("id with a space", dict(app_id="sp ace")),
            ("id not a string", dict(app_id=42)),
            ("secret too short", dict(secret="short")),
            ("secret with a space", dict(secret="has space in it")),
            ("secret not a string", dict(secret=987654321)),
            ("kind uppercase", dict(kind="Assistant")),
            ("kind empty", dict(kind="")),
            ("name blank", dict(name="   ")),
            ("name missing text", dict(name=None)),
            ("capabilities not a list", dict(capabilities="chat")),
            ("capability not a string", dict(capabilities=["ok", 3])),
            ("capability uppercase", dict(capabilities=["UPPER"])),
            ("capability too long", dict(capabilities=["a" * 129])),
            ("too many capabilities", dict(capabilities=[f"c{i}" for i in range(65)])),
            ("endpoint ftp scheme", dict(endpoint="ftp://example.invalid/x")),
            ("endpoint with userinfo", dict(endpoint="https://user:pass@example.invalid/x")),
            ("endpoint without a host", dict(endpoint="http://")),
            ("endpoint not a string", dict(endpoint=7)),
            ("ttl boolean", dict(ttl_seconds=True)),
            ("ttl float", dict(ttl_seconds=60.0)),
            ("ttl below the minimum", dict(ttl_seconds=4)),
            ("ttl above the maximum", dict(ttl_seconds=3601)),
            ("ttl string", dict(ttl_seconds="60")),
        ]
        for label, overrides in cases:
            with self.subTest(label):
                with self.assertRaises(InputError):
                    self.register(**overrides)

        with self.subTest("availability not a boolean"):
            for value in ("yes", 1, None, []):
                with self.assertRaises(InputError):
                    self.registry.report_availability("mercury", SECRET, value)
        with self.subTest("reason not cleaned"):
            with self.assertRaises(InputError):
                self.registry.report_availability("mercury", SECRET, True, "r" * 257)
            with self.assertRaises(InputError):
                self.registry.report_availability("mercury", SECRET, True, 5)
        for bad_id in ("Upper Case", 42):
            with self.subTest(f"get with id {bad_id!r}"):
                with self.assertRaises(InputError):
                    self.registry.get(bad_id)

    # ---- the enrolment plane -------------------------------------------------

    def test_registration_requires_an_operator_enrolment(self):
        with self.assertRaises(NotEnrolled):
            self.registry.register("mercury", SECRET, name="Mercury", kind="assistant")
        self.assertEqual(self.registry.list(), [])          # nothing was written
        self.assertFalse((self.root / FILE_NAME).exists())  # no store at all yet

        self.enroll("mercury", roles=[])  # enrolled, but granted nothing
        with self.assertRaises(RoleRequired):
            self.registry.register("mercury", SECRET, name="Mercury", kind="assistant")
        self.enroll("mercury", roles=("metadata",))
        app, created = self.registry.register("mercury", self.secrets["mercury"], name="Mercury", kind="assistant")
        self.assertTrue(created)
        self.assertEqual(app["roles"], ["metadata"])
        with self.assertRaises(RoleRequired):  # the other planes need their own role
            self.registry.report_availability("mercury", self.secrets["mercury"], True)
        self.registry.revoke("mercury")
        with self.assertRaises(NotEnrolled):   # an update needs the enrolment too
            self.registry.register("mercury", SECRET, name="Mercury", kind="assistant")

    def test_first_registration_refuses_a_wrong_credential_without_consuming_the_enrolment(self):
        """Regression: the approval binds one credential; a wrong first secret is refused,
        the enrolment stands exactly as issued, and no registration was written."""
        self.registry.enroll("mercury", list(ROLES))
        before = self.registry.enrollment("mercury")
        with self.assertRaises(CredentialMismatch):
            self.registry.register("mercury", "wrong-first-credential", name="Mercury", kind="assistant")
        self.assertTrue(self.registry.enrolled("mercury"))               # nothing consumed
        self.assertEqual(self.registry.enrollment("mercury"), before)    # roles and times untouched
        self.assertEqual(self.registry.list(), [])                       # no registration created

    def test_the_bound_credential_claims_the_id_after_a_refused_first_attempt(self):
        _enrollment, issued = self.registry.enroll("mercury", list(ROLES))
        self.assertIsNotNone(issued)                                     # the approval issues its credential once
        with self.assertRaises(CredentialMismatch):
            self.registry.register("mercury", "wrong-first-credential", name="Mercury", kind="assistant")
        app, created = self.registry.register("mercury", issued, name="Mercury", kind="assistant")
        self.assertTrue(created)
        raw = json.loads((self.root / FILE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(raw["apps"]["mercury"]["secretHash"],
                         raw["enrollments"]["mercury"]["credentialHash"])  # the registration inherits the approved verifier

    def test_a_legacy_unbound_enrolment_fails_closed_until_fresh_approval(self):
        """Regression: a store written before credential binding carries no verifier."""
        (self.root / FILE_NAME).write_text(json.dumps({
            "version": 1,
            "apps": {"mercury": stored_record(id="mercury")},
            "enrollments": {"mercury": stored_enrollment(id="mercury")},   # four keys: no credential pair
        }), encoding="utf-8")
        legacy = self.reload()
        self.assertFalse(legacy.enrollment("mercury")["credentialBound"])  # the store says so plainly
        with self.assertRaises(UnboundEnrollment):               # every gated write refuses
            legacy.register("mercury", SECRET, name="Mercury", kind="assistant")
        with self.assertRaises(UnboundEnrollment):
            legacy.report_availability("mercury", SECRET, True)
        with self.assertRaises(UnboundEnrollment):
            legacy.report_capabilities("mercury", SECRET, ["chat"])
        with self.assertRaises(UnboundEnrollment):
            legacy.deregister("mercury", SECRET)
        self.assertIn("mercury", {entry["id"] for entry in legacy.list()})  # the refusals wrote nothing

        fresh, issued = legacy.enroll("mercury", list(ROLES))    # re-approval binds a credential
        self.assertTrue(fresh["credentialBound"])
        self.assertIsNotNone(issued)
        app, created = legacy.register("mercury", issued, name="Mercury", kind="assistant")
        self.assertFalse(created)                                # an existing registration refreshes
        self.assertEqual(app["roles"], list(ROLES))

    def test_the_bound_verifier_survives_a_restart_and_refuses_another_credential(self):
        _record, issued = self.registry.enroll("mercury", list(ROLES))
        self.registry.register("mercury", issued, name="Mercury", kind="assistant")
        restarted = self.reload()
        self.assertTrue(restarted.enrollment("mercury")["credentialBound"])
        app, created = restarted.register("mercury", issued, name="Mercury", kind="assistant")
        self.assertFalse(created)                                # the same credential still binds
        with self.assertRaises(CredentialMismatch):
            restarted.register("mercury", OTHER_SECRET, name="Impersonated", kind="assistant")
        self.assertEqual(restarted.get("mercury")["name"], "Mercury")   # the refusal changed nothing
        self.assertTrue(restarted.enrolled("mercury"))             # and the approval stands

    def test_a_credential_from_an_older_approval_generation_is_stale(self):
        _record, first = self.registry.enroll("mercury", list(ROLES))
        self.registry.register("mercury", first, name="Mercury", kind="assistant")
        self.registry.revoke("mercury")            # revocation leaves the registration inert
        _fresh, second = self.registry.enroll("mercury", list(ROLES))
        self.assertNotEqual(second, first)         # a new operator decision issues a new secret
        for call in (lambda: self.registry.report_availability("mercury", first, True),
                     lambda: self.registry.report_capabilities("mercury", first, ["chat"]),
                     lambda: self.registry.deregister("mercury", first)):
            with self.assertRaises(CredentialMismatch):
                call()
        self.assertIn("mercury", {entry["id"] for entry in self.registry.list()})  # untouched

    def test_revocation_closes_every_gate_until_fresh_approval(self):
        """Regression: revocation withdraws the authority, not merely a role.

        With no active enrolment every credential fails closed — updates, reports
        and self-removal alike — before and after a restart, while the
        registration stays listed. Only a fresh approval issues a credential that
        binds again, and the revoked secret is stale by construction.
        """
        _record, issued = self.registry.enroll("mercury", list(ROLES))
        self.registry.register("mercury", issued, name="Mercury", kind="assistant")
        self.clock.value += 10
        self.registry.revoke("mercury")
        self.assertFalse(self.registry.enrolled("mercury"))
        self.assertEqual(self.registry.get("mercury")["roles"], [])   # still listed, granted nothing

        for call in (lambda: self.registry.register("mercury", issued, name="Mercury", kind="assistant"),
                     lambda: self.registry.report_availability("mercury", issued, True),
                     lambda: self.registry.report_capabilities("mercury", issued, ["chat"]),
                     lambda: self.registry.deregister("mercury", issued)):   # even its own removal
            with self.assertRaises(NotEnrolled):
                call()
        self.assertIn("mercury", {entry["id"] for entry in self.registry.list()})

        restarted = self.reload()                      # a restart changes nothing: the store says revoked
        self.assertIn("mercury", {entry["id"] for entry in restarted.list()})
        with self.assertRaises(NotEnrolled):
            restarted.deregister("mercury", issued)
        with self.assertRaises(NotEnrolled):
            restarted.report_availability("mercury", issued, True)

        _fresh, second = restarted.enroll("mercury", list(ROLES))   # a new operator decision
        self.assertNotEqual(second, issued)                          # and it issues a new credential
        with self.assertRaises(CredentialMismatch):                  # the revoked secret no longer binds
            restarted.report_availability("mercury", issued, True)
        app = restarted.report_availability("mercury", second, True)
        self.assertEqual(app["status"], "available")                 # the fresh credential binds at once
        self.assertEqual(app["roles"], list(ROLES))

    def test_a_copied_verifier_never_answers_without_its_enrolment(self):
        """Regression: the registration's copied verifier is a record, not an authority.

        A store whose registration carries a matching secret but no enrolments
        section authorises nothing — not a read, an update or self-removal.
        Enrolling the id binds a credential of its own; from then on that one
        answers and the orphaned copy is stale.
        """
        salt = "ef" * 16
        digest = hmac.new(bytes.fromhex(salt), SECRET.encode("utf-8"), hashlib.sha256).hexdigest()
        (self.root / FILE_NAME).write_text(json.dumps({
            "version": 1,
            "apps": {"mercury": stored_record(id="mercury", secretSalt=salt, secretHash=digest)},
        }), encoding="utf-8")                            # no enrollments section at all
        orphaned = self.reload()
        self.assertEqual(orphaned.enrollments(), [])
        for call in (lambda: orphaned.register("mercury", SECRET, name="Mercury", kind="assistant"),
                     lambda: orphaned.report_availability("mercury", SECRET, True),
                     lambda: orphaned.report_capabilities("mercury", SECRET, ["chat"]),
                     lambda: orphaned.deregister("mercury", SECRET)):
            with self.assertRaises(NotEnrolled):
                call()
        self.assertIn("mercury", {entry["id"] for entry in orphaned.list()})   # listed, answering nothing

        _record, issued = orphaned.enroll("mercury", list(ROLES))
        self.assertIsNotNone(issued)                       # the approval binds a credential of its own
        with self.assertRaises(CredentialMismatch):        # the copied verifier is not an authority
            orphaned.deregister("mercury", SECRET)
        app, created = orphaned.register("mercury", issued, name="Mercury", kind="assistant")
        self.assertFalse(created)                          # it re-binds: an update of the same record
        self.assertEqual(app["roles"], list(ROLES))
        self.assertEqual(orphaned.report_availability("mercury", issued, True)["status"], "available")

    def test_roles_never_come_from_kind_or_capabilities(self):
        self.enroll("mercury", roles=("metadata",))
        app, _ = self.registry.register(
            "mercury", self.secrets["mercury"], name="Mercury", kind="monitor",
            capabilities=["notify", "deliver", "availability"], endpoint=None)
        self.assertEqual(app["roles"], ["metadata"])       # published metadata grants nothing
        self.assertEqual(app["kind"], "monitor")
        self.assertFalse(self.registry.has_role("mercury", "notify"))
        self.assertFalse(self.registry.has_role("mercury", "availability"))
        with self.assertRaises(RoleRequired):              # it claims notify, and is refused
            self.registry.report_availability("mercury", self.secrets["mercury"], False, reason="shutting down")
        updated = self.registry.report_capabilities("mercury", self.secrets["mercury"], ["notify"])
        self.assertEqual(updated["roles"], ["metadata"])   # still only the granted role
        self.assertEqual(json.loads((self.root / FILE_NAME).read_text(encoding="utf-8"))
                         ["apps"]["mercury"].get("roles"), None)  # never stored on the record

    def test_enrolment_surface_and_validation(self):
        enrollment = self.enroll("mercury")
        self.assertEqual(enrollment["id"], "mercury")
        self.assertEqual(enrollment["roles"], list(ROLES))
        self.assertEqual(enrollment["approvedAt"], iso(BASE))
        self.assertEqual(enrollment["updatedAt"], iso(BASE))
        self.assertTrue(enrollment["credentialBound"])             # the approval bound its credential
        self.assertEqual(self.registry.enrollments(), [enrollment])
        self.assertTrue(self.registry.enrolled("mercury"))
        for role in ROLES:
            self.assertTrue(self.registry.has_role("mercury", role))

        self.assertIsNone(self.registry.enrollment("ghost"))
        self.assertFalse(self.registry.enrolled("ghost"))
        self.assertFalse(self.registry.has_role("ghost", "metadata"))
        with self.assertRaises(UnknownApp):
            self.registry.revoke("ghost")

        for label, roles in [("not a list", "metadata"), ("unknown role", ["owner"]),
                             ("role not a string", [3]), ("mixed", ["metadata", 7])]:
            with self.subTest(label):
                with self.assertRaises(InputError):
                    self.registry.enroll("hygieia", roles)
        with self.assertRaises(InputError):
            self.registry.enroll("Upper Case", ["metadata"])

        deduped = self.enroll("hygieia", ("metadata", "metadata", "notify"))
        self.assertEqual(deduped["roles"], ["metadata", "notify"])
        self.assertEqual(self.registry.enrollments()[0]["id"], "hygieia")  # sorted by id

    def test_renrolment_replaces_roles_and_revocation_is_a_fresh_decision(self):
        self.register(app_id="app-a", name="Alpha")  # the helper enrols every role
        approved = self.registry.enrollment("app-a")["approvedAt"]
        self.clock.value += 50
        changed = self.enroll("app-a", ("metadata", "notify"))
        self.assertEqual(changed["roles"], ["metadata", "notify"])
        self.assertEqual(changed["approvedAt"], approved)      # the approval time is kept
        self.assertEqual(changed["updatedAt"], iso(BASE + 50))

        self.clock.value += 50
        self.registry.revoke("app-a")
        self.assertFalse(self.registry.enrolled("app-a"))
        self.assertIsNone(self.registry.enrollment("app-a"))
        self.assertEqual(self.registry.enrollments(), [])

        # The registration is still listed, but inert: every gated write is refused.
        entry = self.registry.get("app-a")
        self.assertEqual(entry["roles"], [])
        with self.assertRaises(NotEnrolled):
            self.registry.register("app-a", SECRET, name="Alpha", kind="assistant")
        with self.assertRaises(NotEnrolled):
            self.registry.report_availability("app-a", self.secrets["app-a"], True)
        with self.assertRaises(NotEnrolled):
            self.registry.report_capabilities("app-a", self.secrets["app-a"], ["chat"])
        with self.assertRaises(NotEnrolled):           # and even self-removal fails closed
            self.registry.deregister("app-a", self.secrets["app-a"])

        fresh = self.enroll("app-a", ("availability",))
        self.assertEqual(fresh["approvedAt"], iso(BASE + 100))  # a new operator decision
        self.assertNotEqual(fresh["approvedAt"], approved)
        with self.assertRaises(RoleRequired):                   # and only that role
            self.registry.register("app-a", SECRET, name="Alpha", kind="assistant")
        self.registry.report_availability("app-a", self.secrets["app-a"], True)
        self.assertEqual(self.registry.get("app-a")["roles"], ["availability"])

    def test_deregistration_removes_the_registration_and_spends_its_approval(self):
        self.register(app_id="app-a", name="Alpha")
        first_credential = self.secrets["app-a"]
        self.registry.report_availability("app-a", first_credential, True)
        approved = self.registry.enrollment("app-a")["approvedAt"]

        self.registry.deregister("app-a", first_credential)
        with self.assertRaises(UnknownApp):
            self.registry.get("app-a")
        # Removal spends the approval: reclaiming this id is a fresh operator decision.
        self.assertFalse(self.registry.enrolled("app-a"))
        self.assertIsNone(self.registry.enrollment("app-a"))

        self.clock.value += 25  # time passes before the operator reconsiders
        app, created = self.register(app_id="app-a", name="Alpha again")
        self.assertTrue(created)
        self.assertEqual(app["status"], "unreported")  # its availability plane went with it
        self.assertNotEqual(self.registry.enrollment("app-a")["approvedAt"], approved)
        self.assertNotEqual(self.secrets["app-a"], first_credential)
        with self.assertRaises(CredentialMismatch):    # the old credential is stale by construction
            self.registry.report_availability("app-a", first_credential, True)

    def test_deregistration_binds_to_the_credential_alone(self):
        self.register(app_id="app-a", name="Alpha")
        credential = self.secrets["app-a"]
        self.enroll("app-a", [])  # re-enrolment: enrolled, granted nothing, same credential
        with self.assertRaises(RoleRequired):
            self.registry.report_capabilities("app-a", credential, ["chat"])
        removed = self.registry.deregister("app-a", credential)  # removal needs only the credential
        self.assertIsNone(removed)
        self.assertEqual(self.registry.list(), [])
        self.assertFalse(self.registry.enrolled("app-a"))        # and it spent the approval too

    def test_a_normal_shutdown_reports_offline_and_the_registration_survives(self):
        self.register(name="Mercury")
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        registered_at = self.registry.get("mercury")["registeredAt"]

        # A clean shutdown reports offline; it does not deregister.
        self.registry.report_availability("mercury", self.secrets["mercury"], False, reason="shutting down")
        restarted = self.reload()
        app = restarted.get("mercury")
        self.assertEqual(app["name"], "Mercury")                 # the registration survived
        self.assertEqual(app["registeredAt"], registered_at)
        self.assertEqual(app["status"], "offline")
        self.assertFalse(app["available"])
        self.assertEqual(app["offlineReason"], "shutting down")
        self.assertEqual(app["roles"], list(ROLES))              # so did the enrolment

        self.clock.value += 61
        later = self.reload().get("mercury")
        self.assertEqual(later["status"], "expired")             # expiry is derived at read time
        self.assertEqual(later["name"], "Mercury")               # still listed until removed

    def test_a_corrupt_store_fails_loudly(self):
        good = stored_record()
        approved = stored_enrollment()

        def store(apps, enrollments=None):
            data = {"version": 1, "apps": apps}
            if enrollments is not None:
                data["enrollments"] = enrollments
            return json.dumps(data)

        mutations = {
            "garbage text": "not json at all",
            "missing version": "{}",
            "wrong version": '{"version": 2, "apps": {}}',
            "apps not a mapping": '{"version": 1, "apps": []}',
            "record not an object": store({"app": 3}),
            "extra field": store({"app": dict(good, surprise=True)}),
            "missing field": store({"app": {k: v for k, v in good.items() if k != "secretHash"}}),
            "id disagrees with the key": store({"app": dict(good, id="other")}),
            "capabilities not a list": store({"app": dict(good, capabilities="chat")}),
            "capability not a string": store({"app": dict(good, capabilities=["ok", 3])}),
            "name not a string": store({"app": dict(good, name=None)}),
            "kind not a string": store({"app": dict(good, kind=7)}),
            "endpoint not a string": store({"app": dict(good, endpoint=5)}),
            "ttl boolean": store({"app": dict(good, ttlSeconds=True)}),
            "available truthy string": store({"app": dict(good, available="yes",
                                                          reportedAt="2026-01-01T00:00:05+00:00")}),
            "half-written report": store({"app": dict(good, reportedAt="2026-01-01T00:00:05+00:00",
                                               available=None)}),
            "timestamp not a string": store({"app": dict(good, registeredAt=1700000000)}),
            "reportedAt not a string": store({"app": dict(good, reportedAt=1700000000.0,
                                                  available=True)}),
            "reason not a string": store({"app": dict(good, offlineReason=5, available=False,
                                               reportedAt="2026-01-01T00:00:05+00:00")}),
            # the enrolment plane
            "enrollments not a mapping": store({}, []),
            "enrolment key not an id": store({}, {"Upper Case": approved}),
            "enrolment key too long": store({}, {"a" * 65: approved}),
            "enrolment not an object": store({}, {"app": 3}),
            "enrolment extra field": store({}, {"app": dict(approved, surprise=True)}),
            "enrolment missing field": store({}, {"app": {k: v for k, v in approved.items()
                                                        if k != "approvedAt"}}),
            "enrolment id disagrees with the key": store({}, {"app": dict(approved, id="other")}),
            "roles not a list": store({}, {"app": dict(approved, roles="metadata")}),
            "role unknown": store({}, {"app": dict(approved, roles=["owner"])}),
            "role not a string": store({}, {"app": dict(approved, roles=[3])}),
            "repeated role": store({}, {"app": dict(approved, roles=["metadata", "metadata"])}),
            "approvedAt not a string": store({}, {"app": dict(approved, approvedAt=1700000000)}),
            "updatedAt malformed": store({}, {"app": dict(approved, updatedAt="yesterday")}),
            "credential salt malformed": store({}, {"app": dict(approved, credentialSalt="ab" * 15,
                                                        credentialHash="cd" * 32)}),
            "credential hash malformed": store({}, {"app": dict(approved, credentialSalt="ab" * 16,
                                                        credentialHash="cd" * 31)}),
            "credential pair half-written": store({}, {"app": dict(approved, credentialSalt="ab" * 16)}),
        }
        for label, payload in mutations.items():
            with self.subTest(label):
                (self.root / FILE_NAME).write_text(payload, encoding="utf-8")
                with self.assertRaises(ValueError):
                    AppRegistry(self.root, now=self.clock)

        # A bound enrolment loads cleanly: only the credential pair's shape is validated.
        (self.root / FILE_NAME).write_text(
            store({}, {"app": dict(approved, credentialSalt="ab" * 16, credentialHash="cd" * 32)}),
            encoding="utf-8")
        AppRegistry(self.root, now=self.clock)

    def test_registration_touches_nothing_beside_its_own_file(self):
        (self.root / "library.sqlite").write_bytes(b"\x00\x01fixture store")
        (self.root / "workspaces.json").write_text('{"granted": {}}', encoding="utf-8")
        before = {name: hashlib.sha256((self.root / name).read_bytes()).hexdigest()
                  for name in ("library.sqlite", "workspaces.json")}
        self.register()
        self.registry.report_availability("mercury", self.secrets["mercury"], True)
        self.registry.deregister("mercury", self.secrets["mercury"])
        after = {name: hashlib.sha256((self.root / name).read_bytes()).hexdigest() for name in before}
        self.assertEqual(after, before)  # existing stores stay byte-identical
        names = sorted(path.name for path in self.root.iterdir())
        self.assertEqual(names, ["app_registry.json", "library.sqlite", "workspaces.json"])


class QuietHandler(Handler):
    def log_message(self, format, *args):
        pass


class RegistryRoutes(unittest.TestCase):
    SESSION = "t" * 32

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.clock = Clock()
        self.server = self.serve(self.clock)
        self.addCleanup(self.stop, self.server)
        # The operator has already approved the two apps these tests use; each approval
        # issued the credential that id must present from then on.
        self.secrets = {}
        for app_id in ("mercury", "hygieia"):
            _record, issued = self.server.app_registry.enroll(app_id, list(ROLES))
            self.secrets[app_id] = issued

    def serve(self, clock, registry=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        server.expected_host = f"127.0.0.1:{server.server_address[1]}"
        server.pairing = SimpleNamespace(cookie_name="cr_session", session=self.SESSION)
        server.app_registry = registry if registry is not None else AppRegistry(self.root, now=self.clock)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def stop(self, server):
        server.shutdown()
        server.server_close()

    def call(self, method, path, app=None, body=None, session=False, headers=None, server=None):
        connection = http.client.HTTPConnection("127.0.0.1", (server or self.server).server_address[1],
                                                timeout=5)
        request_headers = dict(headers or {})
        if session:
            request_headers["Cookie"] = f"cr_session={self.SESSION}"
        if app is not None:
            request_headers["X-App-Id"], request_headers["X-App-Secret"] = app
        payload = body
        if body is not None and not isinstance(body, (str, bytes)):
            payload = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        connection.close()
        return response.status, (json.loads(raw) if raw else None)

    def test_register_list_detail_and_deregister_flow(self):
        status, body = self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                                 body={"name": "Mercury", "kind": "assistant",
                                       "capabilities": ["chat"], "endpoint": None, "ttlSeconds": 30})
        self.assertEqual(status, 201)
        app = body["app"]
        self.assertEqual(app["id"], "mercury")
        self.assertEqual(app["status"], "unreported")
        self.assertFalse(app["available"])
        self.assertNotIn("secretHash", app)
        self.assertNotIn("secretSalt", app)

        status, body = self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                                 body={"name": "Mercury relay", "kind": "assistant"})
        self.assertEqual(status, 200)  # a metadata update with the own credential
        self.assertEqual(body["app"]["name"], "Mercury relay")

        status, body = self.call("POST", "/api/apps", app=("hygieia", self.secrets["hygieia"]),
                                 body={"name": "Hygieia", "kind": "monitor"})
        self.assertEqual(status, 201)
        self.assertEqual(body["app"]["availabilityTtlSeconds"], DEFAULT_TTL_SECONDS)

        status, body = self.call("GET", "/api/apps", session=True)
        self.assertEqual(status, 200)
        self.assertEqual([entry["id"] for entry in body["apps"]], ["hygieia", "mercury"])

        status, body = self.call("GET", "/api/apps/mercury", app=("mercury", self.secrets["mercury"]))
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["name"], "Mercury relay")

        status, _ = self.call("GET", "/api/apps/nobody-home", session=True)
        self.assertEqual(status, 404)

        status, body = self.call("DELETE", "/api/apps/mercury", app=("mercury", self.secrets["mercury"]))
        self.assertEqual(status, 200)
        self.assertEqual(body["deregistered"], "mercury")
        # The same with a JSON body carrying no fields.
        status, body = self.call("DELETE", "/api/apps/hygieia", app=("hygieia", self.secrets["hygieia"]),
                                 body={})
        self.assertEqual(status, 200)
        status, body = self.call("GET", "/api/apps", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["apps"], [])
        # Deregistration spent both approvals: each id needs fresh operator consent.
        status, body = self.call("GET", "/api/enrollments", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["enrollments"], [])

    def test_availability_reports_and_expiry_over_http(self):
        self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                  body={"name": "Mercury", "kind": "assistant", "ttlSeconds": 5})
        status, body = self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                                 body={"available": True})
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["status"], "available")
        self.assertTrue(body["app"]["available"])
        self.assertIsNotNone(body["app"]["expiresAt"])

        self.clock.value += 5  # exactly at the TTL: still live
        status, body = self.call("GET", "/api/apps/mercury", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["status"], "available")

        self.clock.value += 1
        status, body = self.call("GET", "/api/apps/mercury", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["status"], "expired")
        self.assertFalse(body["app"]["available"])

        status, body = self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                                 body={"available": False, "reason": "waiting for restart"})
        self.assertEqual(status, 200)
        offline = body["app"]
        self.assertEqual(offline["status"], "offline")
        self.assertFalse(offline["available"])
        self.assertEqual(offline["offlineReason"], "waiting for restart")

        status, body = self.call("POST", "/api/apps/mercury/capabilities", app=("mercury", self.secrets["mercury"]),
                                 body={"capabilities": ["chat", "chat"]})
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["capabilities"], ["chat"])
        self.assertEqual(body["app"]["status"], "offline")  # capabilities leave availability alone

        current = self.call("GET", "/api/apps/mercury", session=True)[1]["app"]
        status, _ = self.call("POST", "/api/apps/mercury/availability", app=("ghost-app", "another-secret"),
                              body={"available": True})
        self.assertEqual(status, 403)  # another registered app's credential
        after = self.call("GET", "/api/apps/mercury", session=True)[1]["app"]
        self.assertEqual(after["reportedAt"], current["reportedAt"])  # the refusal changed nothing

    def test_a_restarted_host_sees_the_same_expired_picture(self):
        status, body = self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                                 body={"name": "Mercury", "kind": "assistant", "ttlSeconds": 5})
        self.assertEqual(status, 201)
        registered_at = body["app"]["registeredAt"]
        self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                  body={"available": True})
        self.stop(self.server)  # the host goes down mid-report
        self.clock.value += 6   # the TTL expires while it is down
        restarted = self.serve(self.clock)
        self.addCleanup(self.stop, restarted)

        status, body = self.call("GET", "/api/apps", session=True, server=restarted)
        self.assertEqual(status, 200)
        self.assertEqual(body["apps"][0]["id"], "mercury")   # the registration survived
        self.assertEqual(body["apps"][0]["status"], "expired")  # availability recomputed at read time

        status, _ = self.call("POST", "/api/apps", app=("mercury", OTHER_SECRET),
                              body={"name": "Impersonator", "kind": "assistant"}, server=restarted)
        self.assertEqual(status, 403)  # re-registration binds to the stored secret
        status, body = self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                                 body={"name": "Mercury", "kind": "assistant"}, server=restarted)
        self.assertEqual(status, 200)
        refreshed = body["app"]
        self.assertEqual(refreshed["registeredAt"], registered_at)
        self.assertNotEqual(refreshed["updatedAt"], registered_at)
        self.assertEqual(refreshed["status"], "expired")  # re-registering is not a heartbeat

    def test_a_normal_shutdown_reports_offline_and_the_registration_survives(self):
        status, body = self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                                 body={"name": "Mercury", "kind": "assistant"})
        self.assertEqual(status, 201)
        registered_at = body["app"]["registeredAt"]
        self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                  body={"available": True})
        status, body = self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                                 body={"available": False, "reason": "shutting down"})
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["status"], "offline")

        self.stop(self.server)  # nothing deregistered on the way down
        restarted = self.serve(self.clock)
        self.addCleanup(self.stop, restarted)

        status, body = self.call("GET", "/api/apps/mercury", session=True, server=restarted)
        self.assertEqual(status, 200)
        app = body["app"]
        self.assertEqual(app["name"], "Mercury")            # the registration survived intact
        self.assertEqual(app["registeredAt"], registered_at)
        self.assertEqual(app["status"], "offline")
        self.assertEqual(app["offlineReason"], "shutting down")
        self.assertEqual(app["roles"], list(ROLES))         # and so did its enrolment

        self.clock.value += 61
        status, body = self.call("GET", "/api/apps/mercury", session=True, server=restarted)
        self.assertEqual(body["app"]["status"], "expired")   # expiry is derived at read time
        self.assertEqual(body["app"]["name"], "Mercury")     # still listed until deregistered

    def test_enrolments_survive_a_restart_and_still_gate_roles(self):
        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "vesta", "roles": ["metadata"]})
        self.assertEqual(status, 201)
        vesta_secret = body["secret"]               # the one-time plaintext, returned exactly once
        self.assertTrue(body["enrollment"]["credentialBound"])
        status, body = self.call("POST", "/api/apps", app=("vesta", vesta_secret),
                                 body={"name": "Vesta", "kind": "assistant"})
        self.assertEqual(status, 201)
        approved = self.call("GET", "/api/enrollments/vesta", session=True)[1]["enrollment"]["approvedAt"]

        self.stop(self.server)
        restarted = self.serve(self.clock)
        self.addCleanup(self.stop, restarted)

        status, body = self.call("GET", "/api/enrollments", session=True, server=restarted)
        self.assertEqual(status, 200)
        self.assertEqual([entry["id"] for entry in body["enrollments"]],
                         ["hygieia", "mercury", "vesta"])
        self.assertEqual(body["enrollments"][2]["approvedAt"], approved)

        status, body = self.call("POST", "/api/apps/vesta/availability", app=("vesta", vesta_secret),
                                 body={"available": True}, server=restarted)
        self.assertEqual(status, 403)  # the metadata-only grant survived too
        status, body = self.call("GET", "/api/enrollments/vesta", session=True, server=restarted)
        self.assertEqual(status, 200)
        self.assertEqual(body["enrollment"]["roles"], ["metadata"])  # the grant survived too

        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "vesta", "roles": ["metadata", "availability"]},
                                 server=restarted)
        self.assertEqual(status, 200)  # re-enrolment keeps the approval time and its credential
        self.assertNotIn("secret", body)             # nothing was re-issued: no new plaintext
        status, body = self.call("POST", "/api/apps/vesta/availability", app=("vesta", vesta_secret),
                                 body={"available": True}, server=restarted)
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["status"], "available")

    def test_enrolment_routes_are_operator_only(self):
        status, body = self.call("GET", "/api/enrollments")
        self.assertEqual(status, 401)
        self.assertIn("Sign in", body["error"])

        # An app credential never manages enrolments: it cannot approve its own id.
        status, _ = self.call("POST", "/api/enrollments", app=("mercury", SECRET),
                              body={"id": "ghost-app", "roles": ["metadata"]})
        self.assertEqual(status, 401)
        status, _ = self.call("DELETE", "/api/enrollments/mercury", app=("mercury", SECRET))
        self.assertEqual(status, 401)
        status, _ = self.call("GET", "/api/enrollments/mercury", app=("mercury", SECRET))
        self.assertEqual(status, 401)

        status, body = self.call("PUT", "/api/enrollments", session=True)
        self.assertEqual(status, 405)
        status, _ = self.call("DELETE", "/api/enrollments", session=True)
        self.assertEqual(status, 405)
        status, _ = self.call("PUT", "/api/enrollments/mercury", session=True)
        self.assertEqual(status, 405)

    def test_a_legacy_unbound_enrolment_is_refused_over_http_until_re_approved(self):
        (self.root / FILE_NAME).write_text(json.dumps({
            "version": 1, "apps": {},
            "enrollments": {"mercury": {"id": "mercury", "roles": ["metadata"],
                                        "approvedAt": iso(BASE), "updatedAt": iso(BASE)}},
        }), encoding="utf-8")
        legacy = self.serve(self.clock)
        self.addCleanup(self.stop, legacy)
        status, body = self.call("POST", "/api/apps", app=("mercury", SECRET),
                                 body={"name": "Mercury", "kind": "assistant"}, server=legacy)
        self.assertEqual(status, 403)
        self.assertIn("carries no approved credential", body["error"])
        status, _ = self.call("GET", "/api/apps/mercury", app=("mercury", SECRET), server=legacy)
        self.assertEqual(status, 401)   # a read: an unbound credential is simply not authorized

        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "mercury", "roles": list(ROLES)}, server=legacy)
        self.assertEqual(status, 200)   # re-approval binds a credential and issues it once
        self.assertTrue(body["enrollment"]["credentialBound"])
        self.assertIn("secret", body)
        status, _ = self.call("POST", "/api/apps", app=("mercury", body["secret"]),
                              body={"name": "Mercury", "kind": "assistant"}, server=legacy)
        self.assertEqual(status, 201)

    def test_operator_creates_updates_and_revokes_enrolments(self):
        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "vesta", "roles": ["metadata"]})
        self.assertEqual(status, 201)
        self.assertIn("secret", body)                # the approval issued its credential once
        self.assertTrue(body["enrollment"]["credentialBound"])
        first = body["enrollment"]
        self.assertEqual(first["approvedAt"], iso(BASE))

        self.clock.value += 40
        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "vesta", "roles": ["metadata", "notify"]})
        self.assertEqual(status, 200)  # re-enrolment replaces the role set
        self.assertNotIn("secret", body)             # re-enrolment keeps the issued credential
        second = body["enrollment"]
        self.assertEqual(second["roles"], ["metadata", "notify"])
        self.assertEqual(second["approvedAt"], first["approvedAt"])
        self.assertEqual(second["updatedAt"], iso(BASE + 40))

        status, body = self.call("GET", "/api/enrollments/vesta", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["enrollment"]["roles"], ["metadata", "notify"])
        status, _ = self.call("GET", "/api/enrollments/nobody-home", session=True)
        self.assertEqual(status, 404)

        status, body = self.call("DELETE", "/api/enrollments/vesta", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["revoked"], "vesta")
        status, _ = self.call("GET", "/api/enrollments/vesta", session=True)
        self.assertEqual(status, 404)
        status, _ = self.call("DELETE", "/api/enrollments/vesta", session=True)
        self.assertEqual(status, 404)  # revoking twice is not a second decision

    def test_an_unenrolled_id_is_refused_until_the_operator_enrols_it(self):
        status, body = self.call("POST", "/api/apps", app=("nobody", SECRET),
                                 body={"name": "Nobody", "kind": "assistant"})
        self.assertEqual(status, 403)
        self.assertIn("No operator enrolment", body["error"])

        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "nobody", "roles": ["metadata"]})
        self.assertEqual(status, 201)
        nobody_secret = body["secret"]               # the credential issued with this approval
        status, body = self.call("POST", "/api/apps", app=("nobody", nobody_secret),
                                 body={"name": "Nobody", "kind": "assistant"})
        self.assertEqual(status, 201)
        self.assertEqual(body["app"]["roles"], ["metadata"])

        # Granted metadata only: the other planes stay refused.
        status, body = self.call("POST", "/api/apps/nobody/availability", app=("nobody", nobody_secret),
                                 body={"available": True})
        self.assertEqual(status, 403)
        self.assertIn("availability", body["error"])
        status, body = self.call("POST", "/api/apps/nobody/capabilities", app=("nobody", nobody_secret),
                                 body={"capabilities": ["chat"]})
        self.assertEqual(status, 200)

    def test_a_registered_app_cannot_choose_its_own_roles(self):
        self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                  body={"name": "Mercury", "kind": "assistant"})
        status, _ = self.call("POST", "/api/apps", app=("mercury", SECRET),
                              body={"name": "Mercury", "kind": "assistant", "roles": ["owner"]})
        self.assertEqual(status, 400)  # roles come from the enrolment, never from the body

        status, body = self.call("GET", "/api/apps/mercury", session=True)
        self.assertEqual(body["app"]["roles"], list(ROLES))

        # Revoking over HTTP makes the registration inert; a fresh approval unblocks it.
        status, _ = self.call("DELETE", "/api/enrollments/mercury", session=True)
        self.assertEqual(status, 200)
        status, body = self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                                 body={"available": True})
        self.assertEqual(status, 403)
        self.assertIn("No operator enrolment", body["error"])
        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "mercury", "roles": ["metadata", "availability"]})
        self.assertEqual(status, 201)  # after revocation a fresh approval is a new decision
        fresh_secret = body["secret"]   # and it issued a credential of its own
        self.assertNotEqual(fresh_secret, self.secrets["mercury"])
        status, _ = self.call("POST", "/api/apps/mercury/availability",
                              app=("mercury", self.secrets["mercury"]), body={"available": True})
        self.assertEqual(status, 403)   # the spent approval's credential no longer binds
        status, body = self.call("POST", "/api/apps/mercury/availability", app=("mercury", fresh_secret),
                                 body={"available": True})
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["roles"], ["metadata", "availability"])

    def test_revocation_locks_every_route_until_a_fresh_approval(self):
        """Regression over HTTP: a revoked credential loses every access — list,
        detail, self-removal and metadata updates alike — across a restart, and
        only a fresh approval on the session plane binds it again."""
        secret = self.secrets["mercury"]
        status, _ = self.call("POST", "/api/apps", app=("mercury", secret),
                              body={"name": "Mercury", "kind": "assistant"})
        self.assertEqual(status, 201)

        status, body = self.call("DELETE", "/api/enrollments/mercury", session=True)
        self.assertEqual(status, 200)

        status, _ = self.call("GET", "/api/apps", app=("mercury", secret))
        self.assertEqual(status, 401)                       # the list is closed to it too
        status, _ = self.call("GET", "/api/apps/mercury", app=("mercury", secret))
        self.assertEqual(status, 401)                       # and so is its own detail
        status, body = self.call("DELETE", "/api/apps/mercury", app=("mercury", secret))
        self.assertEqual(status, 403)                       # even self-removal fails closed
        self.assertIn("No operator enrolment", body["error"])
        status, body = self.call("POST", "/api/apps", app=("mercury", secret),
                                 body={"name": "Mercury renamed", "kind": "assistant"})
        self.assertEqual(status, 403)
        self.assertIn("No operator enrolment", body["error"])
        status, _ = self.call("POST", "/api/apps/mercury/availability", app=("mercury", secret),
                              body={"available": True})
        self.assertEqual(status, 403)
        status, body = self.call("GET", "/api/apps", session=True)
        self.assertEqual(status, 200)                       # the operator still sees it listed
        self.assertEqual([entry["id"] for entry in body["apps"]], ["mercury"])
        self.assertEqual(body["apps"][0]["roles"], [])      # granted nothing while revoked

        self.stop(self.server)
        restarted = self.serve(self.clock)
        self.addCleanup(self.stop, restarted)
        status, _ = self.call("GET", "/api/apps/mercury", app=("mercury", secret), server=restarted)
        self.assertEqual(status, 401)                       # a restart changes nothing
        status, body = self.call("DELETE", "/api/apps/mercury", app=("mercury", secret), server=restarted)
        self.assertEqual(status, 403)
        self.assertIn("No operator enrolment", body["error"])

        status, body = self.call("POST", "/api/enrollments", session=True,
                                 body={"id": "mercury", "roles": ["metadata", "availability"]},
                                 server=restarted)
        self.assertEqual(status, 201)                       # revocation made this a fresh decision
        fresh = body["secret"]
        self.assertNotEqual(fresh, secret)
        status, _ = self.call("POST", "/api/apps/mercury/availability", app=("mercury", secret),
                              body={"available": True}, server=restarted)
        self.assertEqual(status, 403)                       # the revoked secret is stale
        status, body = self.call("POST", "/api/apps/mercury/availability", app=("mercury", fresh),
                                 body={"available": True}, server=restarted)
        self.assertEqual(status, 200)                       # the new credential binds immediately
        self.assertEqual(body["app"]["status"], "available")
        status, body = self.call("GET", "/api/enrollments", session=True, server=restarted)
        self.assertEqual(status, 200)
        self.assertEqual([entry["id"] for entry in body["enrollments"]], ["hygieia", "mercury"])

    def test_enrolment_bodies_are_shape_validated(self):
        cases = [
            ("no body", None),
            ("missing roles", {"id": "vesta"}),
            ("missing id", {"roles": ["metadata"]}),
            ("roles not a list", {"id": "vesta", "roles": "metadata"}),
            ("unknown role", {"id": "vesta", "roles": ["owner"]}),
            ("role not a string", {"id": "vesta", "roles": [7]}),
            ("extra field", {"id": "vesta", "roles": [], "note": "x"}),
            ("bad id shape", {"id": "Upper Case", "roles": []}),
            ("empty id", {"id": "", "roles": []}),
        ]
        for label, body in cases:
            with self.subTest(label):
                status, _ = self.call("POST", "/api/enrollments", session=True, body=body)
                self.assertEqual(status, 400)
        ids = [entry["id"] for entry in self.call("GET", "/api/enrollments", session=True)[1]["enrollments"]]
        self.assertEqual(ids, ["hygieia", "mercury"])  # every refused body left the plane alone

    def test_authentication_matrix(self):
        self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                  body={"name": "Mercury", "kind": "assistant"})

        status, body = self.call("GET", "/api/apps")
        self.assertEqual(status, 401)
        self.assertIn("error", body)

        status, _ = self.call("POST", "/api/apps", session=True,
                              body={"name": "Session write", "kind": "assistant"})
        self.assertEqual(status, 401)  # the operator session alone cannot write for an app

        status, _ = self.call("POST", "/api/apps/mercury/availability", session=True,
                              body={"available": True})
        self.assertEqual(status, 401)

        status, _ = self.call("GET", "/api/apps", headers={"X-App-Id": "mercury"})
        self.assertEqual(status, 400)  # one header without the other
        status, _ = self.call("GET", "/api/apps", headers={"X-App-Secret": SECRET})
        self.assertEqual(status, 400)

        status, _ = self.call("GET", "/api/apps", app=("Upper Case", SECRET))
        self.assertEqual(status, 400)  # malformed id shape in the header
        status, _ = self.call("GET", "/api/apps", app=("mercury", "short"))
        self.assertEqual(status, 400)  # malformed secret shape

        unknown = ("ghost-app", "eight-chars")
        status, _ = self.call("GET", "/api/apps/ghost-app", app=unknown)
        self.assertEqual(status, 401)   # a read: an unregistered credential is simply not authorized
        status, _ = self.call("POST", "/api/apps/ghost-app/availability", app=unknown,
                              body={"available": True})
        self.assertEqual(status, 404)   # a scoped write against an id with no registration

        status, _ = self.call("POST", "/api/apps", app=("mercury", OTHER_SECRET),
                              body={"name": "Impersonator", "kind": "assistant"})
        self.assertEqual(status, 403)
        status, body = self.call("GET", "/api/apps/mercury", session=True)
        self.assertEqual(body["app"]["name"], "Mercury")  # the refusal changed nothing

    def test_malformed_bodies_are_refused(self):
        self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                  body={"name": "Mercury", "kind": "assistant"})
        cases = [
            ("register without a body", "POST", "/api/apps", None),
            ("missing name", "POST", "/api/apps", {"kind": "assistant"}),
            ("unexpected field", "POST", "/api/apps", {"name": "M", "kind": "a", "extra": True}),
            ("body not an object", "POST", "/api/apps", [1, 2]),
            ("availability without available", "POST", "/api/apps/mercury/availability",
             {"reason": "late"}),
            ("availability not a boolean", "POST", "/api/apps/mercury/availability",
             {"available": "yes"}),
            ("capabilities not a list", "POST", "/api/apps/mercury/capabilities",
             {"capabilities": "chat"}),
        ]
        for label, method, path, body in cases:
            with self.subTest(label):
                status, _ = self.call(method, path, app=("mercury", self.secrets["mercury"]), body=body)
                self.assertEqual(status, 400)
        # Invalid JSON text with a correct content type.
        status, _ = self.call("POST", "/api/apps", app=("mercury", SECRET),
                              headers={"Content-Type": "application/json"}, body=b"{oops")
        self.assertEqual(status, 400)
        # Every refusal left the registration alone.
        status, body = self.call("GET", "/api/apps/mercury", session=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["app"]["name"], "Mercury")
        self.assertIsNone(body["app"]["reportedAt"])

    def test_method_and_route_shapes(self):
        status, body = self.call("PUT", "/api/apps")
        self.assertEqual(status, 405)
        self.assertIn("GET or POST", body["error"])
        status, _ = self.call("DELETE", "/api/apps")
        self.assertEqual(status, 405)

        status, _ = self.call("POST", "/api/apps/mercury", app=("mercury", SECRET),
                              body={"name": "x"})
        self.assertEqual(status, 405)

        status, _ = self.call("GET", "/api/apps/mercury/capabilities")
        self.assertEqual(status, 405)
        status, _ = self.call("DELETE", "/api/apps/mercury/availability", app=("mercury", SECRET))
        self.assertEqual(status, 405)

    def test_only_the_registry_file_appears_beside_existing_stores(self):
        (self.root / "library.sqlite").write_bytes(b"\x00\x01fixture store")
        (self.root / "workspaces.json").write_text('{"granted": {}}', encoding="utf-8")
        before = {name: hashlib.sha256((self.root / name).read_bytes()).hexdigest()
                  for name in ("library.sqlite", "workspaces.json")}
        self.call("POST", "/api/apps", app=("mercury", self.secrets["mercury"]),
                  body={"name": "Mercury", "kind": "assistant"})
        self.call("POST", "/api/apps/mercury/availability", app=("mercury", self.secrets["mercury"]),
                  body={"available": True})
        self.call("DELETE", "/api/apps/mercury", app=("mercury", self.secrets["mercury"]))
        after = {name: hashlib.sha256((self.root / name).read_bytes()).hexdigest() for name in before}
        self.assertEqual(after, before)
        names = sorted(path.name for path in self.root.iterdir())
        self.assertEqual(names, ["app_registry.json", "library.sqlite", "workspaces.json"])


if __name__ == "__main__":
    unittest.main()
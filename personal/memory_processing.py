"""Optional, durable writer and reviewer for a mind's completed exchanges."""

from datetime import datetime, timezone
from storage_authority import activity
import json
import re
import sqlite3
from threading import Event, Thread

from memory_models import MAX_INPUT
from memories import ID, InputError, clean_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS processing_settings (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), value TEXT NOT NULL,
  approvals TEXT NOT NULL, revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS processing_jobs (
  turn TEXT PRIMARY KEY REFERENCES turns(id), binding TEXT NOT NULL,
  state TEXT NOT NULL, claims TEXT, error TEXT, batch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS memory_derivations (
  outbox TEXT PRIMARY KEY REFERENCES outbox(id), snapshot TEXT NOT NULL
);
"""
DEFAULTS = {
    "enabled": False, "writerPresetId": None, "reviewEnabled": False,
    "reviewerPresetId": None, "processingHost": None,
}
ROLES = ("writer", "reviewer")
STATES = ("queued", "review", "blocked", "failed", "ready", "stored", "discarded")
JOB_STATE = """CASE WHEN processing_jobs.state='ready' AND NOT EXISTS (
   SELECT 1 FROM outbox JOIN memory_derivations ON memory_derivations.outbox=outbox.id
   WHERE outbox.turn=processing_jobs.turn AND outbox.state!='sealed'
) THEN 'stored' ELSE processing_jobs.state END"""
MAX_CLAIMS = 64  # Reviewer batch size: the writer's overflow is paginated, never sliced away.
SSH_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")


def _now():
    return datetime.now(timezone.utc).isoformat()


def migrate(db):
    """Additive, idempotent migration: tolerate a processing_jobs table created before `batch`."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(processing_jobs)")}
    if "batch" not in columns:
        db.execute("ALTER TABLE processing_jobs ADD COLUMN batch INTEGER NOT NULL DEFAULT 0")


def _config(body):
    if not isinstance(body, dict) or not DEFAULTS.keys() <= body.keys() <= DEFAULTS.keys() | {"revision", "approvals"}:
        raise InputError("Invalid memory processing settings.")
    result = {key: body[key] for key in DEFAULTS}
    for key in ("enabled", "reviewEnabled"):
        if type(result[key]) is not bool:
            raise InputError("Choose whether to enable writing and review.")
    for key in ("writerPresetId", "reviewerPresetId"):
        value = result[key]
        if value is not None and (not isinstance(value, str) or ID.fullmatch(value) is None):
            raise InputError("Choose a saved core card.")
    host = result["processingHost"]
    if host is not None and (
        not isinstance(host, dict) or set(host) != {"kind", "host"} or host["kind"] != "ssh"
        or not isinstance(host["host"], str) or not SSH_ALIAS.fullmatch(host["host"])
    ):
        raise InputError("Enter a configured SSH host alias or choose this computer.")
    return result


def _settings(db):
    row = db.execute("SELECT value, approvals, revision FROM processing_settings WHERE singleton=1").fetchone()
    if row:
        return json.loads(row["value"]), json.loads(row["approvals"]), row["revision"]
    return DEFAULTS.copy(), {}, 0


def _claims(result, exchange):
    if (not isinstance(result, dict) or "claims" not in result
            or set(result) - {"claims", "outcomes"}):
        raise InputError("The memory writer returned an invalid result.")
    rows = result["claims"]
    if not isinstance(rows, list):
        raise InputError("The memory writer returned an invalid result.")
    output = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"role", "text"}:
            raise InputError("A memory note is missing its attribution.")
        role = row["role"]
        if role not in ("user", "assistant") or not exchange[role]:
            raise InputError("A memory note has no matching source speaker.")
        text = clean_text(row["text"], label="Derived note", max_bytes=3960)
        note = {"role": role, "text": text}
        if note not in output:
            output.append(note)
    return output


def _approved(result, claims):
    if not isinstance(result, dict) or set(result) != {"approved"}:
        raise InputError("The memory reviewer returned an invalid result.")
    indices = result["approved"]
    if not isinstance(indices, list) or len(indices) > MAX_CLAIMS or not all(
        type(index) is int and 0 <= index < len(claims) for index in indices
    ):
        raise InputError("The memory reviewer did not identify valid notes.")
    return set(indices)


def _outcomes(result, recalled_ids):
    """Lenient outcome labels from the writer's optional outcomes object.

    Only ids the turn actually delivered are accepted; malformed outcome data
    is ignored rather than failing claim processing or inventing confirmation.
    """
    empty = {"used": [], "confirmed": []}
    if not isinstance(result, dict) or "outcomes" not in result:
        return empty
    raw, allowed = result["outcomes"], set(recalled_ids)
    if not isinstance(raw, dict) or not set(raw) <= {"used", "confirmed"}:
        return empty
    output = {}
    for kind in ("used", "confirmed"):
        values = raw.get(kind, [])
        if not isinstance(values, list) or len(values) > 64:
            values = []
        output[kind] = sorted({value for value in values if isinstance(value, str) and value in allowed})
    return output


class MemoryProcessing:
    def __init__(self, conversations, presets, models):
        self.conversations = conversations
        self.library = conversations.library
        self.presets = presets
        self.models = models
        self.stopping = Event()
        self.wake = Event()
        self.worker = Thread(target=self._run, name="memory-processing", daemon=True)
        self.worker.start()

    def _active(self, scope):
        mind = self.library.personal_ai()
        if not mind or scope != mind["id"]:
            raise KeyError(scope)

    def _resolve(self, config, approvals):
        roles = dict.fromkeys(ROLES)
        routes = {}
        cards = {}
        if not config["enabled"]:
            return routes, roles
        for role, preset_id in self._selection(config).items():
            if preset_id is None:
                roles[role] = {"error": "Choose a core card for memory processing."}
                continue
            try:
                if preset_id not in cards:
                    preset = self.presets.get(preset_id)
                    cards[preset_id] = preset, self.models.binding(preset, config["processingHost"])
                preset, binding = cards[preset_id]
            except (RuntimeError, ValueError) as error:
                roles[role] = {"presetId": preset_id, "error": str(error) or "Check the processing core settings."}
                continue
            except (KeyError, OSError):
                roles[role] = {"presetId": preset_id, "error": "Check that the saved core and its settings are available."}
                continue
            key = binding["key"]
            requires = binding["requiresConsent"]
            roles[role] = {
                "presetId": preset_id, "label": binding["label"], "binding": key,
                "requiresConsent": requires, "approved": not requires or approvals.get(role) == key,
            }
            routes[role] = {"preset": preset, "key": key, "model": binding.get("model") or preset.get("model")}
        return routes, roles

    def _selection(self, config):
        writer = config["writerPresetId"] or self.presets.assignments().get("conversation")
        roles = {"writer": writer}
        if config["reviewEnabled"]:
            roles["reviewer"] = config["reviewerPresetId"] or writer
        return roles

    @staticmethod
    def _job_binding(config, routes):
        return {
            "processingHost": config["processingHost"],
            "reviewEnabled": config["reviewEnabled"],
            **{role: [route["preset"]["id"], route["key"]] for role, route in routes.items()},
        }

    def settings(self, scope):
        self._active(scope)
        with self.conversations.db(scope) as db:
            config, approvals, revision = _settings(db)
            counts = dict.fromkeys(STATES, 0)
            counts.update(dict(db.execute(f"SELECT {JOB_STATE} AS progress, COUNT(*) FROM processing_jobs GROUP BY progress")))
        _, roles = self._resolve(config, approvals)
        return {**{key: config[key] for key in DEFAULTS}, "revision": revision, "roles": roles, "counts": counts}

    def preview(self, scope, body):
        self._active(scope)
        config = _config(body)
        with self.conversations.db(scope) as db:
            _, approvals, _ = _settings(db)
        _, roles = self._resolve(config, approvals)
        return {"roles": roles}

    def approve(self, scope):
        """Record consent for every role that requires it, at its CURRENT binding.

        Consent is a recorded preference, not a gate: nothing is refused while a
        destination is unapproved (see ``_allowed``). Reuses the configured core
        selection: for each role whose destination requires consent, record its
        current binding key as approved. Persisted the same way ``configure``
        does (the approvals column), then the queued/blocked jobs are re-checked.
        Returns the fresh settings so the caller sees writer (and reviewer, under
        review) as approved.
        """
        self._active(scope)
        with self.conversations.db(scope) as db:
            config, approvals, revision = _settings(db)
        _, roles = self._resolve(config, approvals)
        approvals = dict(approvals)
        for role, info in roles.items():
            if info and info.get("requiresConsent") and info.get("binding"):
                approvals[role] = info["binding"]
        with self.conversations.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            if _settings(db)[2] != revision:
                config, saved, revision = _settings(db)
                _, roles = self._resolve(config, saved)
                approvals = dict(saved)
                for role, info in roles.items():
                    if info and info.get("requiresConsent") and info.get("binding"):
                        approvals[role] = info["binding"]
            db.execute("""INSERT OR REPLACE INTO processing_settings VALUES (1,?,?,?)""",
                       (json.dumps(config), json.dumps(approvals), revision + 1))
            db.execute("""UPDATE processing_jobs SET state=CASE WHEN claims IS NULL THEN 'queued' ELSE 'review' END,
                          error=NULL WHERE state='blocked'""")
        self.wake.set()
        return self.settings(scope)

    def configure(self, scope, body):
        self._active(scope)
        config = _config(body)
        revision = body.get("revision")
        submitted = body.get("approvals", {})
        if (type(revision) is not int or revision < 0 or not isinstance(submitted, dict)
                or submitted.keys() - set(ROLES) or not all(isinstance(value, str) for value in submitted.values())):
            raise InputError("Reload memory processing settings before saving.")
        with self.conversations.db(scope) as db:
            prior, old, current = _settings(db)
        if revision != current:
            raise InputError("Memory processing settings changed. Reload and try again.")
        routes, roles = self._resolve(config, old)
        binding = self._job_binding(config, routes)
        same_host = prior["processingHost"] == config["processingHost"]
        if config["enabled"]:
            for role, preset_id in self._selection(config).items():
                if role not in binding:
                    saved = (prior.get("_binding") or {}).get(role)
                    binding[role] = saved if same_host and saved and saved[0] == preset_id else [preset_id, None]
        config["_binding"] = binding
        approvals = {}
        # A submitted approval whose binding no longer matches is simply dropped:
        # consent is a recorded preference and never refuses the save.
        for role in roles:
            key = (binding.get(role) or [None, None])[1]
            if key and (old.get(role) == key or submitted.get(role) == key):
                approvals[role] = key
        with self.conversations.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            if _settings(db)[2] != revision:
                raise InputError("Memory processing settings changed. Reload and try again.")
            db.execute("""INSERT OR REPLACE INTO processing_settings VALUES (1,?,?,?)""",
                       (json.dumps(config), json.dumps(approvals), current + 1))
            db.execute("""UPDATE processing_jobs SET state=CASE WHEN claims IS NULL THEN 'queued' ELSE 'review' END,
                          error=NULL WHERE state='blocked'""")
        self.wake.set()
        return self.settings(scope)

    def enqueue(self, db, turn):
        config, _, _ = _settings(db)
        if not config["enabled"]:
            return
        saved = config.get("_binding") or {}
        try:
            selection = self._selection(config)
        except (RuntimeError, ValueError, OSError, sqlite3.Error):
            selection = {role: route[0] for role in ROLES if (route := saved.get(role))}
        binding = self._job_binding(config, {})
        for role, preset_id in selection.items():
            prior = saved.get(role)
            binding[role] = prior if prior and prior[0] == preset_id else [preset_id, None]
        blocked = not (binding.get("writer") or [None])[0] or (
            config["reviewEnabled"] and not (binding.get("reviewer") or [None])[0]
        )
        db.execute("INSERT OR IGNORE INTO processing_jobs(turn,binding,state,error) VALUES (?,?,?,?)", (
            turn, json.dumps(binding), "blocked" if blocked else "queued",
            "Review the selected memory processing cores and their permissions." if blocked else None,
        ))
        self.wake.set()

    def _recalled(self, scope, turn):
        """Delivered memory excerpts for a turn, for independent outcome review."""
        try:
            with self.conversations.db(scope) as db:
                ids = [row[0] for row in db.execute(
                    "SELECT DISTINCT memory FROM memory_events WHERE turn=? "
                    "AND kind IN ('requested','activated') ORDER BY memory LIMIT 12", (turn,))]
            if not ids:
                return []
            recalled = []
            with self.library.open(scope) as store:
                for key in ids:
                    try:
                        item = self.library.entry(store, store.recall(key))
                    except Exception:
                        continue
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        recalled.append({"id": key, "text": text[:1500]})
            return recalled
        except (AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            return []

    @staticmethod
    def _allowed(config, roles):
        # Availability, not consent: consent is a recorded preference (see
        # ``approve``) and never gates an exchange. A role blocks only when its
        # core could not be resolved.
        if not config["enabled"]:
            return False
        writer = roles.get("writer") or {}
        if not writer or writer.get("error"):
            return False
        if config["reviewEnabled"]:
            reviewer = roles.get("reviewer") or {}
            if not reviewer or reviewer.get("error"):
                return False
        return True

    def retry(self, scope, turn_id=None):
        self._active(scope)
        if turn_id is not None and (not isinstance(turn_id, str) or not ID.fullmatch(turn_id)):
            raise InputError("Choose a valid turn.")
        with self.conversations.db(scope) as db:
            db.execute("""UPDATE processing_jobs SET state=CASE WHEN claims IS NULL THEN 'queued' ELSE 'review' END,
                          error=NULL WHERE state IN ('failed','blocked') AND (? IS NULL OR turn=?)""",
                       (turn_id, turn_id))
            db.execute("""UPDATE outbox SET state='queued',error=NULL
                WHERE state='failed' AND (? IS NULL OR turn=?)
                  AND id IN (SELECT outbox FROM memory_derivations)""", (turn_id, turn_id))
        self.wake.set()
        self.conversations.wake.set()
        return self.settings(scope)

    def _permit(self, scope, job):
        with self.conversations.db(scope) as db:
            config, approvals, revision = _settings(db)
        expected = json.loads(job["binding"])
        if (not config["enabled"] or config["processingHost"] != expected["processingHost"]
                or config["reviewEnabled"] != expected["reviewEnabled"]):
            raise ProcessingBlocked("The settings for this exchange changed. Its transcript is saved.")
        routes, roles = self._resolve(config, approvals)
        actual = self._job_binding(config, routes)
        for role in ROLES:
            prior, current = expected.get(role), actual.get(role)
            if prior and current and prior == [current[0], None]:
                expected[role] = current
        if not self._allowed(config, roles):
            raise ProcessingBlocked("A memory processing core is unavailable. Its transcript is saved.")
        if expected != actual:
            raise ProcessingBlocked("The settings or permission for this exchange changed. Its transcript is saved.")
        return config, routes, revision, json.dumps(actual)

    def _job(self, scope):
        with self.conversations.db(scope) as db:
            job = db.execute("""SELECT processing_jobs.*, turns.chat, turns.question, turns.answer, turn_provenance.snapshot
                FROM processing_jobs JOIN turns ON turns.id=processing_jobs.turn
                LEFT JOIN turn_provenance ON turn_provenance.turn=turns.id
                WHERE processing_jobs.state IN ('queued','review') ORDER BY processing_jobs.rowid LIMIT 1""").fetchone()
        if job is None:
            return False
        job = dict(job)
        role = "writer" if job["state"] == "queued" else "reviewer"
        try:
            config, routes, revision, binding = self._permit(scope, job)
            if binding != job["binding"]:
                with self.conversations.db(scope) as db:
                    db.execute("BEGIN IMMEDIATE")
                    if _settings(db)[2] != revision:
                        raise ProcessingBlocked("Memory processing settings changed before sending this exchange.")
                    db.execute("UPDATE processing_jobs SET binding=? WHERE turn=?", (binding, job["turn"]))
                job["binding"] = binding
            exchange = {"id": job["turn"], "user": job["question"], "assistant": job["answer"]}
            stored = json.loads(job["claims"]) if role == "reviewer" else []
            batch = (job["batch"] or 0) if role == "reviewer" else 0
            offset = batch * MAX_CLAIMS
            claims = stored[offset:offset + MAX_CLAIMS] if role == "reviewer" else []
            recalled = self._recalled(scope, job["turn"]) if role == "writer" else []
            payload = {"exchange": exchange, "claims": claims} if role == "reviewer" else {"exchange": exchange}
            if role == "writer" and recalled:
                payload["recalled"] = recalled
            if len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()) > MAX_INPUT:
                if role == "writer" and "recalled" in payload:
                    payload.pop("recalled")
                    recalled = []
                else:
                    raise ProcessingFailed("This exchange exceeds the memory processing input limit. Its full transcript is saved.")
            route = routes[role]
            if self.stopping.is_set():
                return False
            with self.conversations.db(scope) as db:
                if _settings(db)[2] != revision:
                    raise ProcessingBlocked("Memory processing settings changed before sending this exchange.")
            result = self.models.execute(role, route["preset"], payload,
                                         processing_host=config["processingHost"], expected_binding=route["key"])
            if self.stopping.is_set():
                return False
            outcomes = {"used": [], "confirmed": []}
            if role == "writer":
                claims = _claims(result, exchange)
                approved = set(range(len(claims)))
                outcomes = _outcomes(result, [item["id"] for item in recalled])
            else:
                approved = _approved(result, claims)
            _, _, current, _ = self._permit(scope, job)
            with self.conversations.db(scope) as db:
                db.execute("BEGIN IMMEDIATE")
                if self.stopping.is_set():
                    return False
                if revision != current or revision != _settings(db)[2]:
                    raise ProcessingBlocked("Memory processing settings changed during this exchange.")
                if role == "writer":
                    if config["reviewEnabled"] and claims:
                        # Hand every claim to the reviewer; batches preserve overflow past MAX_CLAIMS.
                        self._set_state(db, job["turn"], "review", json.dumps(claims), 0)
                    else:
                        self._publish(db, scope, job, claims, approved, routes)
                        self._set_state(db, job["turn"], "ready" if approved else "discarded", None, 0)
                    if any(outcomes.values()):
                        detail = {"core": route["preset"].get("id"), "model": route["model"]}
                        events = [{"id": key, "kind": kind, "channel": "outcome_review", "detail": detail}
                                  for kind in ("used", "confirmed") for key in outcomes[kind]]
                        from conversations import Conversations
                        Conversations._record_memory_events(db, job["turn"], events)
                else:
                    self._publish(db, scope, job, claims, approved, routes, offset=offset)
                    if offset + MAX_CLAIMS < len(stored):
                        # More claims remain: keep them and advance the batch cursor, staying in review.
                        self._set_state(db, job["turn"], "review", json.dumps(stored), batch + 1)
                    else:
                        published = db.execute("""SELECT 1 FROM outbox JOIN memory_derivations
                            ON memory_derivations.outbox=outbox.id WHERE outbox.turn=? LIMIT 1""",
                            (job["turn"],)).fetchone()
                        self._set_state(db, job["turn"], "ready" if published else "discarded", None, 0)
            self.conversations.wake.set()
        except ProcessingBlocked as error:
            if not self.stopping.is_set():
                with self.conversations.db(scope) as db:
                    self._error(db, job["turn"], "blocked", str(error))
        except ProcessingFailed as error:
            if not self.stopping.is_set():
                with self.conversations.db(scope) as db:
                    self._error(db, job["turn"], "failed", str(error))
        except (RuntimeError, ValueError, KeyError, TypeError, OSError, sqlite3.Error) as error:
            if not self.stopping.is_set():
                reason = str(error).strip() or type(error).__name__
                with self.conversations.db(scope) as db:
                    self._error(db, job["turn"], "failed",
                                f"The memory {role} could not finish: {reason[:300]}")
        return True

    @staticmethod
    def _set_state(db, turn, state, claims, batch=0):
        db.execute("UPDATE processing_jobs SET state=?,claims=?,batch=?,error=NULL WHERE turn=?",
                   (state, claims, batch, turn))

    @staticmethod
    def _error(db, turn, state, error):
        db.execute("UPDATE processing_jobs SET state=?,error=? WHERE turn=?", (state, error, turn))

    @staticmethod
    def _publish(db, scope, job, claims, approved, routes, offset=0):
        if not approved:
            return
        source = json.loads(job["snapshot"]) if job["snapshot"] else {}
        for index, note in enumerate(claims):
            if index not in approved:
                continue
            position = offset + index
            op = f"{job['chat']}/{job['turn']}/derived/{position + 1}"
            role = note["role"]
            attribution = "Derived note from a user statement" if role == "user" else "Derived note from an assistant statement"
            body = f"{attribution}: {note['text']}"
            processing = {role: {
                key: route["preset"][key] for key in ("id", "name", "runtimeId", "provider", "model", "effort")
                if route["preset"].get(key) is not None
            } for role, route in routes.items()}
            for role_name, route in routes.items():
                if route.get("model"):
                    processing[role_name]["model"] = route["model"]
            provenance = {**source, "scopeId": scope, "conversationId": job["chat"], "turnId": job["turn"],
                          "derivedMemory": {"sourceRole": role, "processedAt": _now(), "cores": processing,
                                            "reviewed": "reviewer" in routes}}
            db.execute("INSERT INTO outbox(id,turn,role,part,body) VALUES (?,?,?,?,?)",
                       (op, job["turn"], "derived-" + role, position + 1, body))
            db.execute("INSERT INTO memory_derivations VALUES (?,?)", (op, json.dumps(provenance)))

    def _run(self):
        while not self.stopping.is_set():
            self.wake.clear()
            progressed = False
            try:
                for scope in self.conversations.stored_scopes():
                    if self.stopping.is_set():
                        return
                    with activity(self.library, scope):
                        progressed = self._job(scope) or progressed
            except (RuntimeError, ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                progressed = False
            if not progressed:
                self.wake.wait(3)

    def close(self):
        self.stopping.set()
        self.wake.set()
        self.worker.join(timeout=3)


class ProcessingBlocked(RuntimeError):
    pass


class ProcessingFailed(RuntimeError):
    pass

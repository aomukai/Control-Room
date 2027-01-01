"""Scoped direct and Codex transcripts with a restartable capture outbox."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
from uuid import uuid4

from chatgpt_plan import MODEL, last_compaction
from memory_processing import JOB_STATE, SCHEMA as PROCESSING_SCHEMA, migrate as migrate_processing
from memories import InputError, clean_text, MAX_MESSAGE_BYTES
from storage_authority import HostLease, activity
from native_runtime import CONVERSATION_PROFILE

ID = r"[0-9a-f]{32}"
PLAN_CORE = "chatgpt-plan:"
UNSET = object()
# Final turn states. A turn also needs its continuation chain resolved (see read).
TERMINAL_TURN_STATES = ("complete", "failed", "interrupted", "canceled")
# The stored chat title is "<provider name> · <truncated question>" (see
# begin_native). A reader that has no turn question left to show strips that
# leading provider prefix rather than presenting it as the title.
TITLE_LIMIT = 120
QUESTION_LIMIT = 200
ROUTE = re.compile(rf"/api/mycelia/({ID})/conversations(?:/({ID})(?:/(turns|retry))?)?")
# Durable, ordered lifecycle events for host-owned continuation and steering.
# Each kind names one fact the runtime actually observed when it wrote the row,
# and nothing more: there is no delivery confirmation the runtime cannot make.
LIFECYCLE_KINDS = (
    # The runtime accepted and validated a handover. Not the save: the turn row
    # written by the terminal capture is what makes the checkpoint durable.
    "checkpoint.accepted",
    # The runtime refused a handoff in this turn, with the reason it refused it.
    "checkpoint.rejected",
    # A saved checkpoint the host is holding for the user's reply.
    "checkpoint.decision_requested",
    # The user's answer was accepted and its single successor started.
    "decision.answered",
    # The pending decision was cancelled instead, so no successor will run.
    "decision.cancelled",
    # The host started the single successor turn for a verified checkpoint.
    "continuation.started",
    # The host resolved a continuation with no successor (failed, cancelled, or
    # a restart). Never emitted for a plain clear, which starts nothing.
    "continuation.failed",
    # A verified checkpoint the host deliberately did not continue, with the
    # reason. Never a pause: a held decision is reported as the decision it is.
    "continuation.skipped",
    # The live turn accepted a steering message into its queue.
    "steer.accepted",
    # The live agent reported it injected the steering message.
    "steer.delivered",
    # The live agent reported the steering message failed, or never answered.
    "steer.failed",
)
# The execution grant: one capability, for one conversation, for a bounded
# time. A grant is a lease, never an immortal capability: a leaked or abandoned
# one must stop working on its own, exactly as if it had been revoked. The table
# is kept separate from the schema literal so the store can recreate it if an
# early layout keyed a grant by mind alone (see migrate_conversations).
GRANT_TTL = 24 * 60 * 60
EXECUTION_GRANTS = """
CREATE TABLE IF NOT EXISTS execution_grants(
 scope TEXT NOT NULL, conversation TEXT NOT NULL, workspace TEXT NOT NULL, path TEXT NOT NULL,
 mode TEXT NOT NULL, created TEXT NOT NULL, expires TEXT NOT NULL, PRIMARY KEY (scope, conversation));
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY,title TEXT NOT NULL,created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS turns(
 id TEXT PRIMARY KEY,chat TEXT NOT NULL REFERENCES chats(id),created TEXT NOT NULL,
 question TEXT NOT NULL,answer TEXT,error TEXT,core TEXT NOT NULL,state TEXT NOT NULL,
 capture INTEGER NOT NULL,evidence TEXT NOT NULL DEFAULT '[]',
 steers TEXT NOT NULL DEFAULT '[]');
CREATE UNIQUE INDEX IF NOT EXISTS active_turn ON turns(chat) WHERE state='running';
CREATE TABLE IF NOT EXISTS chat_kinds(
 id TEXT PRIMARY KEY REFERENCES chats(id),
 kind TEXT NOT NULL CHECK (kind IN ('native','chatgpt-import')));
CREATE TABLE IF NOT EXISTS native_details(
 turn TEXT PRIMARY KEY REFERENCES turns(id), activity TEXT);
CREATE TABLE IF NOT EXISTS chat_plan_accounts(
 chat TEXT PRIMARY KEY REFERENCES chats(id), account TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_identities(
 chat TEXT PRIMARY KEY REFERENCES chats(id), identity TEXT);
CREATE TABLE IF NOT EXISTS turn_provenance(
 turn TEXT PRIMARY KEY REFERENCES turns(id), snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plan_turn_context(
 turn TEXT PRIMARY KEY REFERENCES turns(id),
 account TEXT NOT NULL, model TEXT NOT NULL, items TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(
 id TEXT PRIMARY KEY,turn TEXT NOT NULL REFERENCES turns(id),role TEXT NOT NULL,
 part INTEGER NOT NULL,body TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'queued',
 error TEXT,receipt TEXT);
CREATE TABLE IF NOT EXISTS memory_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 turn TEXT NOT NULL REFERENCES turns(id),
 memory TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('requested','activated','used','confirmed')),
 channel TEXT NOT NULL,
 detail TEXT,
 created TEXT NOT NULL,
 UNIQUE(turn,memory,kind,channel));
CREATE INDEX IF NOT EXISTS memory_events_turn ON memory_events(turn);
CREATE TABLE IF NOT EXISTS lifecycle_events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 scope TEXT NOT NULL,
 conversation TEXT NOT NULL,
 turn TEXT NOT NULL,
 pred_turn TEXT,
 succ_turn TEXT,
 kind TEXT NOT NULL,
 state TEXT,
 detail TEXT,
 created TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS lifecycle_events_scope ON lifecycle_events(scope, conversation, seq);
CREATE INDEX IF NOT EXISTS lifecycle_events_turn ON lifecycle_events(turn, seq);
CREATE TABLE IF NOT EXISTS pending_decisions(
 id TEXT PRIMARY KEY,scope TEXT NOT NULL,conversation TEXT NOT NULL,turn TEXT NOT NULL,
 question TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',successor TEXT,reason TEXT,
 created TEXT NOT NULL,resolved TEXT,continuation TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS pending_decision_turn ON pending_decisions(scope, turn);
""" + EXECUTION_GRANTS + PROCESSING_SCHEMA


def now():
    return datetime.now(timezone.utc).isoformat()


def grant_expiry(created=None):
    """The instant a grant stops being in force, bounded from its creation.

    Called with ``None`` for a grant written now, or with a stored ``created``
    when an old row without an expiry has to be bounded from when it was made.
    An unreadable creation time yields an already-expired lease: a legacy grant
    is never silently kept forever."""
    if created is None:
        base = datetime.now(timezone.utc)
    else:
        try:
            base = datetime.fromisoformat(utc_timestamp(created))
        except InputError:
            base = datetime.now(timezone.utc) - timedelta(seconds=GRANT_TTL)
    return (base + timedelta(seconds=GRANT_TTL)).isoformat()


def utc_timestamp(value):
    """One ISO-8601 instant in the store's canonical UTC form, so timestamps
    compare lexicographically. A naive value is refused rather than guessed."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise InputError("Invalid timestamp.") from None
    if parsed.tzinfo is None:
        raise InputError("The timestamp needs a UTC offset.")
    return parsed.astimezone(timezone.utc).isoformat()


def capture_parts(text):
    # The authority accepts 4 KiB per logical memory. Leave room for the attribution.
    chunk, used = [], 0
    for char in text:
        size = len(char.encode("utf-8"))
        if used + size > 3960:
            yield "".join(chunk)
            chunk, used = [], 0
        chunk.append(char)
        used += size
    if chunk:
        yield "".join(chunk)


def transcript_text(text, limit=None):
    if not isinstance(text, str):
        return None
    # Protocol text is supplied by an external process and may contain isolated surrogates.
    clean = text[:limit].encode("utf-8", errors="replace").decode("utf-8")
    return clean or None


def collapse(text):
    """One line of prose: whitespace collapsed, never empty by accident."""
    return " ".join(text.split()) if isinstance(text, str) else ""


def readable_title(question, stored):
    """The readable conversation title: its first turn question, or the stored
    title with the "<provider name> · " prefix begin_native wrote removed.

    A question is always preferred: the stored title holds only its first 44
    characters after the provider prefix, so returning it here would truncate a
    conversation a reader can fully see in its first turn."""
    text = collapse(question)[:TITLE_LIMIT]
    if text:
        return text
    title = re.sub(r"^[^·\n]{1,64} · ", "", collapse(stored))
    return title[:TITLE_LIMIT]


def delegation_ids(execution_id):
    """Stable (chat_id, turn_id) for one subagent execution, so a duplicate
    completion, retry or parent-rollover replay lands on the same rows."""
    chat = hashlib.sha256(("delegation:" + execution_id).encode()).hexdigest()[:32]
    turn = hashlib.sha256(("delegation-turn:" + execution_id).encode()).hexdigest()[:32]
    return chat, turn


def decision_id(conversation, turn):
    """Stable id for one checkpoint's pending decision, so a duplicate answer,
    a retry or a browser reply lands on the same row and the same successor."""
    return hashlib.sha256(f"decision:{conversation}:{turn}".encode()).hexdigest()[:32]


def chat_state(path):
    """The durable conversation state behind the runtime-file panel (§8.3).

    Returns ``(running, owed, readable)``: conversation ids whose chat store
    still records a running turn, ids owing a continuation or a pending
    decision, and whether the store could be read at all. An absent store is
    readable and empty — there is no conversation that could owe anything. A
    store that exists but cannot be read is not readable, which the caller
    must treat as "retain everything", never as "nothing owed"."""
    running, owed = set(), set()
    path = Path(path)
    if not path.is_file():
        return running, owed, True
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=4)) as db:
            running = {row[0] for row in db.execute(
                "SELECT DISTINCT chat FROM turns WHERE state='running'")}
            owed = {row[0] for row in db.execute(
                "SELECT DISTINCT chat FROM turns WHERE continuation='pending'")}
            owed |= {row[0] for row in db.execute(
                "SELECT DISTINCT conversation FROM pending_decisions WHERE state IN ('pending','starting')")}
    except sqlite3.Error:
        return set(), set(), False
    return running, owed, True


def runtime_state(library):
    """Every durable conversation id behind the runtime-file panel (§8.3).

    ``(running, owed, blocked)``: a running turn the store still records, a
    conversation owing a continuation or a pending decision, and the reason no
    complete answer exists. Live sessions come from the registry instead; this
    is the half that survives a restart."""
    running, owed, blocked = set(), set(), None
    for scope in library.registered_ids():
        found_running, found_owed, readable = chat_state(library.root / f"chat-{scope}.sqlite3")
        if not readable:
            blocked = "a mind's conversation store could not be read"
            continue
        running |= found_running
        owed |= found_owed
    return running, owed, blocked


def migrate_conversations(db):
    """Additive, idempotent migration: tolerate a turns table created before
    mid-turn steering was recorded, or before host-owned continuation links."""
    added = {
        "steers": "TEXT NOT NULL DEFAULT '[]'",
        # Host-owned continuation of a saved checkpoint. ``continuation`` is the
        # turn's own state (pending -> started | failed); ``continued_into`` is
        # the successor turn it was continued into; ``continuation_owner`` says
        # who may manage it ('host', the default, or 'caller'); the error is the
        # reason a pending continuation was resolved without a successor.
        "continuation": "TEXT",
        "continued_into": "TEXT",
        "continuation_owner": "TEXT",
        "continuation_error": "TEXT",
        # The bounded snapshot the host needs to rebuild and continue this turn
        # after a restart (see native_runtime._continuation_snapshot). Written
        # with the pending continuation and never cleared by a later resolution.
        "continuation_snapshot": "TEXT",
        # The turn this one continues (a rollover or an answered decision). The
        # chain is structural, so a reader never has to infer it from prose.
        "predecessor": "TEXT",
    }
    columns = {row["name"] for row in db.execute("PRAGMA table_info(turns)")}
    for name, declaration in added.items():
        if name not in columns:
            db.execute(f"ALTER TABLE turns ADD COLUMN {name} {declaration}")
    # A decision recorded before continuation snapshots existed cannot recover
    # its checkpoint after a restart; it stays visible and cancellable, and a
    # reader is never asked to answer one the host cannot rebuild.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_decisions'").fetchone():
        decision_columns = {row["name"] for row in db.execute("PRAGMA table_info(pending_decisions)")}
        if "continuation" not in decision_columns:
            db.execute("ALTER TABLE pending_decisions ADD COLUMN continuation TEXT")
    # An early execution grant was keyed by mind alone, so its row cannot say
    # which conversation the capability belonged to. A grant is revocable consent
    # re-read on every turn, so the mis-shaped table is dropped, not guessed at.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_grants'").fetchone():
        grant_columns = {row["name"] for row in db.execute("PRAGMA table_info(execution_grants)")}
        if "conversation" not in grant_columns:
            db.execute("DROP TABLE execution_grants")
            db.executescript(EXECUTION_GRANTS)
        elif "expires" not in grant_columns:
            # A grant recorded before expiries existed becomes a bounded lease
            # from its own creation, so a fresh one keeps working and an ancient
            # one stops, instead of being silently kept forever.
            db.execute("ALTER TABLE execution_grants ADD COLUMN expires TEXT")
            for row in db.execute("SELECT rowid, created FROM execution_grants "
                                  "WHERE expires IS NULL").fetchall():
                db.execute("UPDATE execution_grants SET expires=? WHERE rowid=?",
                           (grant_expiry(row["created"]), row["rowid"]))


def _task_entry(row, titles, *, require=True):
    """One durable turn as an Active Tasks entry, or None when a feed that only
    shows real state has nothing to show for it.

    ``states`` is a subset of the feed's own vocabulary: running and approval
    come only from a live session, so here only the durable facts appear —
    decision, checkpoint."""
    snapshot = json.loads(row["snapshot"]) if row["snapshot"] else {}
    decision = row["decision_state"] in ("pending", "starting")
    owner = "caller" if row["continuation_owner"] == "caller" else "host"
    states = []
    if decision:
        states.append("decision")
    # A saved checkpoint awaiting continuation: the turn's own pending
    # continuation, or the continuation snapshot a pending decision can replay.
    if row["continuation"] == "pending" or (
            decision and row["decision_continuation"] is not None):
        states.append("checkpoint")
    if require and not states:
        return None
    if snapshot.get("profile") == CONVERSATION_PROFILE or owner == "caller":
        origin = "mercury"
    else:
        origin = "ide"
    updated = row["created"]
    for candidate in (row["decision_created"], snapshot.get("completedAt")):
        if isinstance(candidate, str) and isinstance(updated, str) and candidate > updated:
            updated = candidate
    return {
        "id": row["id"],
        "turnId": row["id"],
        "conversationId": row["chat"],
        "title": titles.get(row["chat"]) or "",
        "question": collapse(row["question"])[:QUESTION_LIMIT],
        "workspaceId": snapshot.get("workspace"),
        "workspaceName": None,
        "presetId": snapshot.get("presetId"),
        "runtimeId": snapshot.get("runtime") or snapshot.get("runtimeName"),
        "core": row["core"] or snapshot.get("core"),
        "origin": origin,
        "states": states,
        "created": row["created"],
        "updated": updated,
        # The unresolved decision's own id, so a reader can resolve exactly this
        # one. None for a turn with no decision, or one already resolved.
        "decisionId": row["decision_id"] if decision else None,
    }


class Conversations:
    def __init__(self, library, root, *, plan=None):
        self.library = library
        self.root = Path(root)
        self.plan = plan
        self.memory_processing = None
        self.presets = None
        self.lock = HostLease(self.root)
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.recovery_lock = threading.Lock()
        self.recovered_scope = None
        for scope in self.stored_scopes():
            with self.db(scope):
                pass
        self.worker = threading.Thread(target=self.process, name="memory-capture", daemon=True)
        self.worker.start()

    def stored_scopes(self):
        active = self.library.personal_ai()
        if active is not None and self.library.state_path(active["id"], "chat").is_file():
            with activity(self.library):
                if hasattr(type(self.library), "require_volume"):
                    try:
                        self.library.require_volume(active["id"])
                    except (ValueError, OSError, sqlite3.Error):
                        return  # Leave recovery and the outbox untouched until available.
            yield active["id"]

    def recover(self, db, scope):
        if self.recovered_scope == scope:
            return
        with self.recovery_lock:
            if self.recovered_scope == scope:
                return
            active = self.library.personal_ai()
            if active is None or active["id"] != scope:
                return
            with db:
                db.execute("BEGIN IMMEDIATE")
                unfinished = db.execute("""SELECT turns.*, activity, native_details.turn AS native_turn
                    FROM turns LEFT JOIN native_details ON native_details.turn=turns.id WHERE state='running'"""
                ).fetchall()
                from card_worker import folder
                for turn in unfinished:
                    if (folder(self.root, scope, turn["chat"]) / turn["id"] / "binding").is_file():
                        continue
                    db.execute("UPDATE turns SET state='interrupted',error=? WHERE id=?",
                               ("Host stopped before a final answer was saved.", turn["id"]))
                    activity = turn["activity"]
                    if turn["native_turn"] is not None:
                        activity = ((activity + "; ") if activity else "") + "Host interrupted the native turn."
                        db.execute("UPDATE native_details SET activity=? WHERE turn=?", (activity, turn["id"]))
                    self.complete_provenance(db, turn["id"])
                    if turn["capture"]:
                        self.queue(db, turn["chat"], turn["id"], turn["question"], turn["answer"], activity)
                # A continuation recorded as pending is not resolved here. Its
                # sealed checkpoint is still durable, and the bounded snapshot
                # written with it is enough to re-adopt and continue the turn
                # after a restart (see pending_continuations and
                # AgentRuntimes.adopt_pending). A restart is never itself a
                # failure, so no continuation.failed event is fabricated for it.
                # A decision claimed for answering has no answer after a restart:
                # the start it belonged to cannot be recovered, so it resolves
                # like any other continuation with no successor. A decision still
                # pending stays pending: it is durable, visible and cancellable.
                claimed = "The host restarted while the decision was being answered."
                for decision in db.execute(
                    "SELECT id, conversation, turn FROM pending_decisions WHERE scope=? AND state='starting'",
                    (scope,),
                ).fetchall():
                    db.execute("UPDATE pending_decisions SET state='failed',reason=?,resolved=? WHERE id=?",
                               (claimed, now(), decision["id"]))
                    db.execute("UPDATE turns SET continuation='failed',continuation_error=? WHERE id=?",
                               (claimed, decision["turn"]))
                    self._insert_lifecycle(db, scope, decision["conversation"], decision["turn"],
                                           "continuation.failed", state="failed",
                                           detail={"reason": claimed, "restart": True})
            self.recovered_scope = scope

    @contextmanager
    def db(self, scope):
        with activity(self.library, scope):
            self.library.require_personal(scope)
            with closing(sqlite3.connect(self.library.state_path(scope, "chat"), timeout=8)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(SCHEMA)
                migrate_processing(db)
                migrate_conversations(db)
                self.recover(db, scope)
                with db:
                    yield db

    def list(self, scope):
        with self.db(scope) as db:
            rows = db.execute("""SELECT chats.*, COALESCE(chat_kinds.kind,'direct') AS kind FROM chats
                LEFT JOIN chat_kinds ON chat_kinds.id=chats.id ORDER BY created DESC""")
            conversations = [dict(row) for row in rows]
        available = []
        if self.plan is not None:
            try:
                models = self.plan.models()
            except RuntimeError:
                models = []
            available.extend({"id": PLAN_CORE + row["id"], "name": row["name"],
                              "provider": "chatgpt-plan", "model": row["id"]} for row in models)
        return {"conversations": conversations, "cores": available}

    def create(self, scope, title):
        title = clean_text(title, label="Conversation title", max_bytes=200)
        key, at = uuid4().hex, now()
        with self.db(scope) as db:
            db.execute("INSERT INTO chats VALUES (?,?,?)", (key, title, at))
        return {"id": key, "title": title, "created": at, "kind": "direct"}

    def record_exchange(self, scope, chat, question, answer, *, title="Card chat", provenance=None,
                        memory_events=None):
        """Record one completed card-chat exchange into the shared store and feed
        it to memory processing, mirroring what ``send`` does at turn completion:
        a complete turn row, a turn-provenance snapshot (when given), an outbox
        capture of the raw exchange, and an ``enqueue`` into the writer/reviewer
        pipeline. Reused by the plain card chat so its memory path is the IDE's,
        with no bespoke mechanics.

        ``provenance`` is the card-chat's execution provenance (identity, core,
        provider, model, presetId, ...), attached exactly as native/plan turns
        attach theirs so a memory can name the model that produced it.
        ``chat`` is a stable id derived from the card, so successive turns land
        in the one chat instead of creating a new one each time.
        """
        chat = clean_text(chat, label="Conversation id", max_bytes=200)
        title = clean_text(title, label="Conversation title", max_bytes=200)
        question = transcript_text(question, MAX_MESSAGE_BYTES)
        answer = transcript_text(answer, MAX_MESSAGE_BYTES)
        details = dict(provenance or {})
        identity = details.pop("identity", None)
        origin = details.pop("origin", "chat")
        delivered = []
        for event in (memory_events or []):
            if (not isinstance(event, dict) or not isinstance(event.get("id"), str)
                    or event.get("kind") not in ("requested", "activated")
                    or not isinstance(event.get("channel"), str)):
                raise InputError("Invalid memory event.")
            delivered.append(event)
        ids = list(dict.fromkeys(event["id"] for event in delivered))
        if ids:
            details["retrievalIds"] = list(dict.fromkeys([*(details.get("retrievalIds") or []), *ids]))
        key, at = uuid4().hex, now()
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM chats WHERE id=?", (chat,)).fetchone() is None:
                db.execute("INSERT INTO chats VALUES (?,?,?)", (chat, title, at))
            db.execute("INSERT INTO turns(id,chat,created,question,answer,core,state,capture,evidence) "
                       "VALUES(?,?,?,?,?,?,'complete',1,?)",
                       (key, chat, at, question or "", answer, "card-chat", json.dumps(ids)))
            if provenance is not None:
                self.record_provenance(db, scope, chat, key, origin, identity, startedAt=at, **details)
                self.complete_provenance(db, key)
            self._record_memory_events(db, key, delivered, at)
            self._note_used(db, key, answer)
            self.queue(db, chat, key, question, answer)
            if self.memory_processing is not None:
                self.memory_processing.enqueue(db, key)
        self.wake.set()
        return key

    def record_delegation(self, scope, parent_chat, parent_turn, record, *, question, answer=None):
        """Capture one delegated subagent execution as its own Mycelium experience.

        The execution lands in its own chat/turn (deterministic ids from the OMP
        execution id) with its own provenance: execution id, parent execution /
        turn / conversation, tool call id, role, core id, configured and
        observed model, objective, status and transcript availability. The
        exchange is queued through the normal outbox and memory-processing
        pipeline. Idempotent per execution id, so a duplicate completion, retry
        or parent-rollover replay can neither duplicate nor misattribute it.
        """
        if not isinstance(record, dict) or not isinstance(record.get("executionId"), str) or not record["executionId"]:
            raise InputError("A delegation record needs an execution id.")
        execution = clean_text(record["executionId"], label="Execution ID", max_bytes=200)
        chat, turn = delegation_ids(execution)
        question = transcript_text(question, MAX_MESSAGE_BYTES)
        answer = transcript_text(answer, MAX_MESSAGE_BYTES)
        title = ("Delegation · " + str(record.get("role") or "subagent") + " · " + execution)[:200]
        details = {key: value for key, value in dict(record).items() if value is not None}
        identity = details.pop("identity", None)
        origin = details.pop("origin", "delegation")
        details.setdefault("parentConversationId", parent_chat)
        details.setdefault("parentTurnId", parent_turn)
        created = now()
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM turns WHERE id=?", (turn,)).fetchone() is not None:
                return turn
            if db.execute("SELECT 1 FROM chats WHERE id=?", (chat,)).fetchone() is None:
                db.execute("INSERT INTO chats VALUES (?,?,?)", (chat, title, created))
            db.execute("INSERT INTO turns(id,chat,created,question,answer,core,state,capture) "
                       "VALUES(?,?,?,?,?,?,'complete',1)",
                       (turn, chat, created, question or "", answer, "delegation"))
            self.record_provenance(db, scope, chat, turn, origin, identity,
                                   startedAt=created, **details)
            self.complete_provenance(db, turn)
            self.queue(db, chat, turn, question, answer)
            if self.memory_processing is not None:
                self.memory_processing.enqueue(db, turn)
        self.wake.set()
        return turn

    def read(self, scope, chat):
        with self.db(scope) as db:
            r = db.execute("""SELECT chats.*, COALESCE(chat_kinds.kind,'direct') AS kind FROM chats
                LEFT JOIN chat_kinds ON chat_kinds.id=chats.id WHERE chats.id=?""", (chat,)).fetchone()
            if r is None:
                raise KeyError(chat)
            turns = []
            decisions = {row["turn"]: row for row in db.execute(
                "SELECT * FROM pending_decisions WHERE scope=? AND conversation=?", (scope, chat))}
            for t in db.execute(f"""SELECT turns.*, activity, turn_provenance.snapshot,
                                {JOB_STATE} AS processingState, processing_jobs.error AS processingError FROM turns
                                LEFT JOIN native_details ON native_details.turn=turns.id
                                LEFT JOIN turn_provenance ON turn_provenance.turn=turns.id
                                LEFT JOIN processing_jobs ON processing_jobs.turn=turns.id
                                WHERE chat=? ORDER BY turns.rowid""", (chat,)):
                turn = dict(t)
                processing_state = turn.pop("processingState")
                processing_error = turn.pop("processingError")
                if processing_state:
                    turn["memoryProcessing"] = {"state": processing_state, "error": processing_error}
                snapshot = turn.pop("snapshot")
                if snapshot is not None:
                    turn["provenance"] = json.loads(snapshot)
                turn["evidence"] = json.loads(turn["evidence"])
                turn["memoryEvents"] = [
                    {"id": row["memory"], "kind": row["kind"], "channel": row["channel"]}
                    for row in db.execute(
                        "SELECT memory,kind,channel FROM memory_events WHERE turn=? ORDER BY id",
                        (t["id"],))
                ]
                turn["steers"] = json.loads(turn["steers"] or "[]")
                turn["receipts"] = [dict(row) for row in db.execute(
                    "SELECT role,part,state,error,receipt FROM outbox WHERE turn=? ORDER BY rowid", (t["id"],))]
                owner = turn.pop("continuation_owner")
                turn["continuation"] = {
                    "state": turn.pop("continuation"),
                    "owner": "caller" if owner == "caller" else "host",
                    "sessionId": turn.pop("continued_into"),
                    "message": turn.pop("continuation_error"),
                }
                # A decision is visible only while it is unresolved: an answered
                # or cancelled one is history, kept on the row and in the log.
                decision = decisions.get(t["id"])
                turn["pendingDecision"] = (self._decision(decision)
                                           if decision is not None
                                           and decision["state"] in ("pending", "starting") else None)
                turns.append(turn)
            # A turn is terminal only when its own state is final and the whole
            # continuation chain it started has resolved. Following the chain is
            # how a reader sees a complete turn that is still being continued.
            by_id = {turn["id"]: turn for turn in turns}

            def resolved(turn, seen):
                if turn["state"] not in TERMINAL_TURN_STATES:
                    return False
                if turn["continuation"]["state"] in ("pending", "starting", "awaiting_decision"):
                    return False
                successor = by_id.get(turn["continuation"]["sessionId"])
                if successor is None or successor["id"] in seen:
                    return True
                return resolved(successor, seen | {turn["id"]})

            for turn in turns:
                turn["terminal"] = resolved(turn, set())
            return {**dict(r), "turns": turns}

    # One durable turn with everything the feed and discovery read: its own
    # facts, the provenance snapshot, and its unresolved decision, when any.
    TASK_TURNS = """
        SELECT turns.id, turns.chat, turns.question, turns.created, turns.core,
               turns.continuation, turns.continuation_owner,
               turn_provenance.snapshot,
               pending_decisions.id AS decision_id,
               pending_decisions.state AS decision_state,
               pending_decisions.created AS decision_created,
               pending_decisions.continuation AS decision_continuation
        FROM turns
        LEFT JOIN turn_provenance ON turn_provenance.turn = turns.id
        LEFT JOIN pending_decisions ON pending_decisions.turn = turns.id
        WHERE {where}
        ORDER BY turns.rowid
    """

    @staticmethod
    def _readable_titles(db, chats):
        """One readable title per conversation: its first non-empty question,
        else the stored title with the provider prefix removed."""
        chats = [chat for chat in dict.fromkeys(chats) if chat]
        titles = {}
        if not chats:
            return titles
        marks = ",".join("?" for _ in chats)
        stored = {row["id"]: row["title"] for row in db.execute(
            f"SELECT id,title FROM chats WHERE id IN ({marks})", tuple(chats))}
        first: dict = {}
        for row in db.execute(
                f"SELECT chat,question FROM turns WHERE chat IN ({marks}) ORDER BY turns.rowid",
                tuple(chats)):
            if row["chat"] not in first:
                text = collapse(row["question"])
                if text:
                    first[row["chat"]] = text
        for chat in chats:
            titles[chat] = readable_title(first.get(chat), stored.get(chat, ""))
        return titles

    def _task_entries(self, db, rows, *, require=True):
        titles = self._readable_titles(db, {row["chat"] for row in rows})
        entries = []
        for row in rows:
            entry = _task_entry(row, titles, require=require)
            if entry is not None:
                entries.append(entry)
        return entries

    def active_turns(self, scope):
        """The durable Active Tasks feed: turns still waiting on a reader.

        A pending decision, or a turn whose continuation is still pending. A
        recorded delegation is deliberately absent: its status is the runtime's
        last report, read once when the parent turn committed (see
        acp_runtime._capture_delegations), and nothing ever revisits it — a
        non-terminal snapshot would therefore hold a finished execution in the
        feed forever. The execution stays discoverable as the conversation it
        is. One entry per turn, with the states it actually carries."""
        where = "pending_decisions.state IN ('pending','starting') OR turns.continuation='pending'"
        with self.db(scope) as db:
            rows = db.execute(self.TASK_TURNS.format(where=where)).fetchall()
            return self._task_entries(db, rows)

    def turn_entries(self, scope, turn_ids):
        """The same entries for named turns, including a still-running one that
        a feed filter would skip. Used to enrich a live session's own turn."""
        turn_ids = [turn for turn in dict.fromkeys(turn_ids) if turn]
        if not turn_ids:
            return []
        marks = ",".join("?" for _ in turn_ids)
        with self.db(scope) as db:
            rows = db.execute(self.TASK_TURNS.format(where=f"turns.id IN ({marks})"),
                              tuple(turn_ids)).fetchall()
            return self._task_entries(db, rows, require=False)

    def chat_details(self, scope, chats):
        """Readable title, last activity, origin and durable status for the named
        conversations, for the IDE's saved-chat discovery.

        ``status`` never reports "running": only the live runtime knows that, and
        the caller overlays it. A conversation that is both delegated and paused
        reports the pause, which is what a reader must act on."""
        chats = [chat for chat in dict.fromkeys(chats) if chat]
        if not chats:
            return {}
        marks = ",".join("?" for _ in chats)
        with self.db(scope) as db:
            titles = self._readable_titles(db, chats)
            created = {row["id"]: row["created"] for row in db.execute(
                f"SELECT id,created FROM chats WHERE id IN ({marks})", tuple(chats))}
            rows = db.execute(f"""
                SELECT turns.chat, turns.created, turns.core, turns.continuation,
                       turns.continuation_owner, turn_provenance.snapshot,
                       pending_decisions.state AS decision_state
                FROM turns
                LEFT JOIN turn_provenance ON turn_provenance.turn = turns.id
                LEFT JOIN pending_decisions ON pending_decisions.turn = turns.id
                WHERE turns.chat IN ({marks}) ORDER BY turns.rowid
            """, tuple(chats)).fetchall()
        details = {chat: {"title": titles[chat], "updated": created.get(chat), "origin": "ide",
                          "decision": False, "checkpoint": False, "delegated": False}
                   for chat in chats}
        for row in rows:
            detail = details[row["chat"]]
            if isinstance(row["created"], str) and (
                    detail["updated"] is None or row["created"] > detail["updated"]):
                detail["updated"] = row["created"]
            snapshot = json.loads(row["snapshot"]) if row["snapshot"] else {}
            if row["core"] == "delegation":
                detail["delegated"] = True
                detail["origin"] = "delegation"
            elif detail["origin"] != "delegation" and (
                    snapshot.get("profile") == CONVERSATION_PROFILE
                    or row["continuation_owner"] == "caller"):
                detail["origin"] = "mercury"
            if row["decision_state"] in ("pending", "starting"):
                detail["decision"] = True
            if row["continuation"] == "pending":
                detail["checkpoint"] = True
        for detail in details.values():
            detail["status"] = ("decision" if detail["decision"] else
                                "checkpoint" if detail["checkpoint"] else
                                "delegated" if detail["delegated"] else "saved")
        return details

    def delegation_chats(self, scope, workspace):
        """Delegation conversations recorded for one workspace grant.

        A delegation execution has no conversations/conversation_providers row of
        its own, so the workspace it ran in — recorded in its provenance by the
        runtime that captured it — is the key a reader binds it to. A record
        without one is not discoverable this way, and is never guessed."""
        if not workspace:
            return []
        with self.db(scope) as db:
            rows = db.execute("""SELECT turns.chat, turns.id, turns.created,
                                        turn_provenance.snapshot
                FROM turns LEFT JOIN turn_provenance ON turn_provenance.turn = turns.id
                WHERE turns.core='delegation'""").fetchall()
        found = []
        for row in rows:
            snapshot = json.loads(row["snapshot"]) if row["snapshot"] else {}
            if snapshot.get("workspace") == workspace:
                found.append({"chat": row["chat"], "turnId": row["id"],
                              "created": row["created"], "status": snapshot.get("status")})
        return found

    @staticmethod
    def check_identity(identity, expected_id):
        current = identity["id"] if identity else None
        if expected_id is not UNSET and expected_id != current:
            raise InputError("The selected identity changed. Refresh this mind and try again.")
        return current

    @staticmethod
    def bind_identity(db, chat, identity, *, persist=True):
        selected = identity["id"] if identity else None
        row = db.execute("SELECT identity FROM chat_identities WHERE chat=?", (chat,)).fetchone()
        if row is not None:
            previous = row["identity"]
        elif db.execute("SELECT 1 FROM turns WHERE chat=? LIMIT 1", (chat,)).fetchone():
            previous = None  # A legacy conversation started without an identity anchor.
        else:
            previous = selected
        if previous != selected:
            raise InputError("This conversation belongs to a different identity. Start a new conversation.")
        if row is None and persist:
            db.execute("INSERT INTO chat_identities VALUES (?,?)", (chat, selected))

    def validate_identity(self, scope, conversation_id):
        with self.library.identity_guard(scope) as identity, self.db(scope) as db:
            if conversation_id is not None and db.execute(
                "SELECT 1 FROM chats WHERE id=?", (conversation_id,)
            ).fetchone():
                self.bind_identity(db, conversation_id, identity, persist=False)
            return identity

    def grant(self, scope, conversation_id):
        """This conversation's execution grant: the one workspace a turn of it
        may act in, and whether it may write there.

        The grant is a capability for one conversation, never for the mind at
        large: it is the only path from that conversation to execution, it is
        read on every turn, and a revocation, a narrower mode or an elapsed
        lease takes effect at the next start. A rollover continues the same
        conversation id, so a legitimate handover keeps the grant while it is
        still in force; a different conversation never inherits one. An expired
        grant is absent, so a caller never has to special-case a dead row."""
        with self.db(scope) as db:
            row = db.execute(
                "SELECT workspace, path, mode, created, expires FROM execution_grants "
                "WHERE scope=? AND conversation=? AND expires > ?",
                (scope, conversation_id, now())).fetchone()
        return None if row is None else {"scopeId": scope, "conversationId": conversation_id,
                                         "workspaceId": row["workspace"], "path": row["path"],
                                         "mode": row["mode"], "createdAt": row["created"],
                                         "expiresAt": row["expires"]}

    def set_grant(self, scope, conversation_id, workspace, path, mode):
        """Record (or replace) one conversation's execution grant.

        Only a native conversation this mind owns may hold a grant, so an id
        from another mind (or a chat of another kind) is refused here rather than
        at the turn that would have used it. Replacing a grant never rewrites a
        conversation: the next turn re-reads whatever is granted now. The lease
        is bounded from this write, so a grant never outlives its own TTL."""
        if not isinstance(conversation_id, str) or not re.fullmatch(ID, conversation_id):
            raise InputError("Invalid conversation for an execution grant.")
        if mode not in ("read", "write"):
            raise InputError("Invalid execution grant mode.")
        workspace, path = transcript_text(workspace, 128), transcript_text(path, 4096)
        if not workspace or not path:
            raise InputError("Invalid execution grant workspace.")
        with self.db(scope) as db:
            if not db.execute("SELECT 1 FROM chat_kinds WHERE id=? AND kind='native'",
                              (conversation_id,)).fetchone():
                raise InputError("Unknown conversation for this Mycelium.")
            created = now()
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO execution_grants(scope,conversation,workspace,path,mode,created,expires) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(scope,conversation) DO UPDATE SET "
                "workspace=excluded.workspace, path=excluded.path, mode=excluded.mode, "
                "created=excluded.created, expires=excluded.expires",
                (scope, conversation_id, workspace, path, mode, created, grant_expiry(created)))
        return self.grant(scope, conversation_id)

    def clear_grant(self, scope, conversation_id):
        """Revoke one conversation's execution grant, reporting whether one
        existed. The next turn of that conversation starts with no execution
        scope instead of the workspace just revoked."""
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            return bool(db.execute("DELETE FROM execution_grants WHERE scope=? AND conversation=?",
                                   (scope, conversation_id)).rowcount)

    @staticmethod
    def record_provenance(db, scope, chat, turn, origin, identity, **details):
        snapshot = {key: value for key, value in details.items() if value is not None}
        snapshot.update({"scopeId": scope, "conversationId": chat, "turnId": turn, "origin": origin})
        if identity is not None:
            snapshot["identity"] = identity
        db.execute("INSERT INTO turn_provenance VALUES (?,?)", (turn, json.dumps(snapshot, allow_nan=False)))

    @staticmethod
    def complete_provenance(db, turn, **details):
        row = db.execute("SELECT snapshot FROM turn_provenance WHERE turn=?", (turn,)).fetchone()
        if row is None:
            return
        snapshot = json.loads(row["snapshot"])
        if "completedAt" in snapshot:
            return
        snapshot.update({key: value for key, value in details.items() if value is not None})
        snapshot["completedAt"] = now()
        db.execute("UPDATE turn_provenance SET snapshot=? WHERE turn=?", (json.dumps(snapshot, allow_nan=False), turn))

    @staticmethod
    def _record_memory_events(db, turn, events, created=None):
        """Append delivery/outcome evidence. Never rewrite an earlier event."""
        created = created or now()
        for event in events:
            kind, channel, memory = event.get("kind"), event.get("channel"), event.get("id")
            if kind not in ("requested", "activated", "used", "confirmed"):
                raise InputError("Invalid memory event kind.")
            if not isinstance(memory, str) or not memory or not isinstance(channel, str) or not channel:
                raise InputError("Invalid memory event.")
            detail = event.get("detail")
            db.execute(
                "INSERT OR IGNORE INTO memory_events(turn,memory,kind,channel,detail,created) "
                "VALUES (?,?,?,?,?,?)",
                (turn, memory, kind, channel,
                 json.dumps(detail, ensure_ascii=False, allow_nan=False) if detail is not None else None,
                 created),
            )

    @staticmethod
    def _note_used(db, turn, answer):
        """A delivered memory cited in the answer is evidence of actual use.
        Citation is checked only against what was delivered to this turn, and
        never marks a memory as confirmed."""
        if not isinstance(answer, str) or not answer:
            return
        cited = {key.lower() for key in re.findall(
            r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])", answer)}
        if not cited:
            return
        delivered = {row[0] for row in db.execute(
            "SELECT DISTINCT memory FROM memory_events WHERE turn=? AND kind IN ('requested','activated')",
            (turn,))}
        for memory in sorted(cited & delivered):
            db.execute(
                "INSERT OR IGNORE INTO memory_events(turn,memory,kind,channel,created) "
                "VALUES (?,?,'used','answer_citation',?)",
                (turn, memory, now()),
            )

    def record_recall(self, scope, chat, turn, ids, *, via="recall"):
        """Record delivered memory receipts before their text reaches the core."""
        active = self.library.personal_ai()
        if active is None or active["id"] != scope:
            raise InputError("Memory recall belongs to the active mind.")
        self.library.validate_recall_ids(scope, ids)
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT state, evidence, snapshot FROM turns
                LEFT JOIN turn_provenance ON turn_provenance.turn=turns.id
                WHERE turns.id=? AND turns.chat=?""", (turn, chat)).fetchone()
            if row is None:
                raise KeyError(turn)
            if row["state"] != "running":
                raise InputError("Memory recall is available while this turn is running.")
            snapshot = json.loads(row["snapshot"]) if row["snapshot"] is not None else None
            previous = (snapshot or {}).get("retrievalIds", [])
            merged = list(dict.fromkeys([*json.loads(row["evidence"]), *previous, *ids]))
            db.execute("UPDATE turns SET evidence=? WHERE id=?", (json.dumps(merged), turn))
            if snapshot is not None:
                snapshot["retrievalIds"] = merged
                db.execute("UPDATE turn_provenance SET snapshot=? WHERE turn=?",
                           (json.dumps(snapshot, allow_nan=False), turn))
            self._record_memory_events(
                db, turn,
                [{"id": key, "kind": "requested", "channel": via} for key in dict.fromkeys(ids)])

    def record_confirmation(self, scope, chat, turn, ids, *, channel="verification", detail=None):
        """Record an independently supplied confirmation, separate from any
        retrieval delivery or answer citation. Confirmations are never inferred
        from the fact that a memory was returned to a core."""
        active = self.library.personal_ai()
        if active is None or active["id"] != scope:
            raise InputError("Memory confirms belong to the active mind.")
        ids = list(dict.fromkeys(ids))
        if not ids:
            return 0
        self.library.validate_recall_ids(scope, ids)
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM turns WHERE id=? AND chat=?", (turn, chat)).fetchone() is None:
                raise KeyError(turn)
            self._record_memory_events(
                db, turn,
                [{"id": key, "kind": "confirmed", "channel": channel, "detail": detail} for key in ids])
        return len(ids)

    def plan_selection(self, request):
        core, preset_id = request.get("core"), request.get("presetId")
        preset = None
        if preset_id is not None:
            if not isinstance(preset_id, str) or not re.fullmatch(ID, preset_id) or self.presets is None:
                raise InputError("Choose an available ChatGPT plan preset.")
            preset = self.presets.get(preset_id)
            if preset["runtimeId"] != "chatgpt-plan" or preset["provider"] != "chatgpt-plan":
                raise InputError("Choose a preset for direct ChatGPT plan chat.")
            expected = PLAN_CORE + preset["model"]
            if "core" in request and core != expected:
                raise InputError("The selected model does not match the preset.")
            core = expected
        model = core.removeprefix(PLAN_CORE) if isinstance(core, str) and core.startswith(PLAN_CORE) else None
        if self.plan is None or model is None or not MODEL.fullmatch(model):
            raise InputError("Choose an available ChatGPT plan model.")
        return core, model, preset

    def send(self, scope, chat, request):
        prompt = clean_text(request["question"], label="Message", max_bytes=MAX_MESSAGE_BYTES, strip=False)
        remember, key = request.get("capture", True), request["id"]
        if type(remember) is not bool:
            raise InputError("Choose an available core and a memory preference.")
        if not isinstance(key, str) or not re.fullmatch(ID, key):
            raise InputError("Invalid client turn ID.")
        with self.library.identity_guard(scope) as identity, self.db(scope) as db:
            self.check_identity(identity, request.get("identityId", UNSET))
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM chats WHERE id=?", (chat,)).fetchone() is None:
                raise KeyError(chat)
            if db.execute("SELECT 1 FROM chat_kinds WHERE id=?", (chat,)).fetchone():
                raise InputError("Choose a direct conversation to send a message to this core.")
            self.bind_identity(db, chat, identity)
            prior = db.execute("""SELECT turns.*, turn_provenance.snapshot FROM turns
                LEFT JOIN turn_provenance ON turn_provenance.turn=turns.id WHERE turns.id=?""", (key,)).fetchone()
            if prior:
                old_preset = json.loads(prior["snapshot"]).get("presetId") if prior["snapshot"] else None
                if ((prior["chat"], prior["question"], prior["core"], prior["capture"], old_preset)
                        != (chat, prompt, request.get("core", prior["core"]), remember, request.get("presetId"))):
                    raise InputError("This turn ID belongs to a different request.")
                return self.read(scope, chat)
            core, plan_model, preset = self.plan_selection(request)
            preset_id = preset["id"] if preset else None
            if db.execute("SELECT 1 FROM turns WHERE chat=? AND state='running'", (chat,)).fetchone():
                raise FileExistsError("This conversation is still answering the previous turn.")
            at = now()
            share_memory = identity is not None
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture) VALUES(?,?,?,?,?,'running',?)",
                       (key, chat, at, prompt, core, remember))
            self.record_provenance(db, scope, chat, key, "plan", identity, core=core, runtime="chatgpt-plan",
                                   provider="chatgpt-plan", model=plan_model,
                                   configuredEffort=(preset or {}).get("effort"), effectiveEffort="unknown",
                                   presetId=preset_id, corePreset=preset,
                                   coreSealed=(bool(preset["sealedAt"])
                                               if preset and "sealedAt" in preset else None),
                                   sessionId=chat, startedAt=at, retrievalIds=[],
                                   openaiRecall=share_memory if identity is not None else None)
        observed = {}
        try:
            options = ({"effort": preset["effort"], "observed": observed}
                       if preset and preset.get("effort") is not None else {})
            if share_memory:
                from recall_tools import RecallTools

                options["recall"] = RecallTools(
                    self.library, scope,
                    on_recall=lambda ids, tool: self.record_recall(scope, chat, key, ids, via=tool),
                    attribution={"turn_id": key, "task_or_session_id": chat,
                                 "core_card_revision": self.library.card_revision(
                                     preset_id, (preset or {}).get("sealedAt")) if preset_id else None},
                )
            token, account = self.plan.credentials_for_model(plan_model)
            with self.db(scope) as db:
                db.execute("INSERT OR IGNORE INTO chat_plan_accounts VALUES (?,?)", (chat, account))
                previous = db.execute("SELECT account FROM chat_plan_accounts WHERE chat=?", (chat,)).fetchone()
                if previous["account"] != account:
                    raise RuntimeError("This conversation belongs to another ChatGPT account. Start a new one.")
                history = self.history(db, chat, account=account, model=plan_model,
                                       memory_card=preset_id if share_memory else None)
            response, items, actual = self.plan.ask(plan_model, prompt, [], history=history,
                                                    token=token, account=account, identity=identity, **options)
            replay = (key, account, plan_model, json.dumps(items, allow_nan=False))
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            with self.db(scope) as db:
                db.execute("UPDATE turns SET state='failed',error=? WHERE id=?", (str(error), key))
                self.complete_provenance(db, key, **observed, openaiRecall=share_memory if identity is not None else None)
                if remember:
                    self.queue(db, chat, key, prompt)
            self.wake.set()
            return self.read(scope, chat)
        with self.db(scope) as db:
            db.execute("UPDATE turns SET state='complete',answer=? WHERE id=?", (response, key))
            self._note_used(db, key, response)
            db.execute("INSERT INTO plan_turn_context VALUES (?,?,?,?)", replay)
            self.complete_provenance(db, key, model=actual.get("model"), effort=actual.get("effort"),
                                     transmittedEffort=observed.get("transmittedEffort"),
                                     acknowledgedEffort=observed.get("acknowledgedEffort", actual.get("effort")),
                                     openaiRecall=share_memory if identity is not None else None)
            if remember:
                self.queue(db, chat, key, prompt, response)
                if self.memory_processing is not None:
                    self.memory_processing.enqueue(db, key)
        self.wake.set()
        return self.read(scope, chat)

    @staticmethod
    def history(db, chat, *, account=None, model=None, memory_card=None):
        rows = db.execute(
            """SELECT question, answer, plan_turn_context.items, turn_provenance.snapshot FROM turns
               LEFT JOIN plan_turn_context ON plan_turn_context.turn=turns.id
                 AND plan_turn_context.account=? AND plan_turn_context.model=?
               LEFT JOIN turn_provenance ON turn_provenance.turn=turns.id
               WHERE turns.chat=? AND turns.state='complete' ORDER BY turns.rowid DESC""",
            (account, model, chat),
        )
        batches = []
        use_exact = True
        for row in rows:
            if use_exact and row["items"] is not None:
                snapshot = json.loads(row["snapshot"]) if row["snapshot"] is not None else {}
                # An older batch may carry tool output, including in opaque
                # compaction. Only the same currently allowed card can replay it.
                use_exact = snapshot.get("openaiRecall") is False or (
                    memory_card is not None and snapshot.get("openaiRecall") is True
                    and snapshot.get("presetId") == memory_card
                )
            if row["items"] is not None and use_exact:
                items = json.loads(row["items"])
                if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
                    raise RuntimeError("Saved ChatGPT provider context is invalid.")
                boundary = last_compaction(items)
                if boundary is not None:
                    batches.append(items[boundary:])
                    break
                batches.append(items)
            else:
                batches.append((
                    {"role": "user", "text": row["question"]},
                    {"role": "assistant", "text": row["answer"]},
                ))
        return [item for batch in reversed(batches) for item in batch]

    @staticmethod
    def queue(db, chat, key, question, answer=None, activity=None):
        for role, text in (("user", question), ("assistant", answer), ("activity", activity)):
            if not text:
                continue
            for i, part in enumerate(capture_parts(text), start=1):
                op = f"{chat}/{key}/{role}/{i}"
                db.execute("INSERT OR IGNORE INTO outbox(id,turn,role,part,body) VALUES(?,?,?,?,?)",
                           (op, key, role, i, f"{role.capitalize()}: {part}"))

    def begin_native(self, scope, conversation_id, turn_id, question, *, runtime_name="Codex",
                     provenance=None, identity=UNSET, continuation_owner=None, predecessor=None):
        if not all(isinstance(value, str) and re.fullmatch(ID, value)
                   for value in (conversation_id, turn_id)):
            raise InputError("Invalid conversation or turn ID.")
        if predecessor is not None and not isinstance(predecessor, str):
            raise InputError("Invalid predecessor turn.")
        question = clean_text(question, label="Message", max_bytes=MAX_MESSAGE_BYTES, strip=False)
        runtime_name = transcript_text(runtime_name, 64) or "Codex"
        at = now()
        with self.library.identity_guard(scope) as selected_identity, self.db(scope) as db:
            if identity is not UNSET:
                self.check_identity(selected_identity, identity["id"] if identity else None)
            db.execute("BEGIN IMMEDIATE")
            chat = db.execute("SELECT 1 FROM chats WHERE id=?", (conversation_id,)).fetchone()
            if not chat:
                title = runtime_name + " · " + " ".join(question.split())[:44]
                db.execute("INSERT INTO chats VALUES (?,?,?)", (conversation_id, title, at))
                db.execute("INSERT INTO chat_kinds VALUES (?,'native')", (conversation_id,))
            elif not db.execute(
                "SELECT 1 FROM chat_kinds WHERE id=? AND kind='native'", (conversation_id,)
            ).fetchone():
                raise InputError("This ID belongs to another conversation type.")
            self.bind_identity(db, conversation_id, selected_identity)
            core = "codex-native" if runtime_name == "Codex" else runtime_name
            provenance = dict(provenance or {})
            # A child owns an ordinary native conversation. Recover its lineage
            # from the sealed chain even when the original parent is gone.
            helper = provenance.get("helper")
            parent = provenance.get("subagentParent")
            if predecessor:
                prior = db.execute("""SELECT p.snapshot FROM turns t JOIN turn_provenance p
                    ON t.id=p.turn WHERE t.chat=? AND t.id=?""",
                    (conversation_id, predecessor)).fetchone()
                if prior:
                    origin = json.loads(prior["snapshot"])
                    if origin.get("parentTurnId"):
                        parent = (origin["parentConversationId"], origin["parentTurnId"])
            if parent is not None:
                if not predecessor:
                    self.native_turn(db, *parent)
                if parent[0] == conversation_id:
                    raise InputError("A subagent needs its own conversation.")
            if not predecessor:
                # Only an independent turn in this conversation supersedes a pause.
                # An answer in flight owns its decision until it commits or rolls back.
                reason = "Superseded by a new turn in this conversation."
                for pause in db.execute(
                    "SELECT turn,id FROM pending_decisions WHERE scope=? AND conversation=? AND state='pending'",
                    (scope, conversation_id),
                ).fetchall():
                    self._cancel_pending(db, scope, conversation_id, pause["turn"], pause["id"], reason)
                for checkpoint in db.execute(
                    "SELECT id FROM turns WHERE chat=? AND continuation='pending' "
                    "AND COALESCE(continuation_owner,'host')='host'", (conversation_id,),
                ).fetchall():
                    self._fail_pending(db, scope, conversation_id, checkpoint["id"], reason)
            initial_retrieval = list(dict.fromkeys(provenance.get("retrievalIds") or []))
            db.execute("INSERT INTO turns(id,chat,created,question,core,state,capture,evidence,continuation_owner,"
                       "predecessor) VALUES(?,?,?,?,?,'running',1,?,?,?)",
                       (turn_id, conversation_id, at, question, core, json.dumps(initial_retrieval),
                        continuation_owner, predecessor))
            db.execute("INSERT INTO native_details VALUES (?,NULL)", (turn_id,))
            self.record_provenance(
                db, scope, conversation_id, turn_id, "native", selected_identity,
                core=provenance.get("core", core), coreSealed=provenance.get("coreSealed"),
                runtime=provenance.get("runtime", runtime_name),
                runtimeName=provenance.get("runtimeName", runtime_name),
                provider=provenance.get("provider"), modelProvider=provenance.get("modelProvider"),
                model=provenance.get("model"),
                configuredEffort=(provenance.get("corePreset") or {}).get("effort"), effectiveEffort="unknown",
                effort=provenance.get("effort"), workspace=provenance.get("workspace"),
                retrievalIds=initial_retrieval, sessionId=provenance.get("sessionId", turn_id),
                presetId=provenance.get("presetId"), corePreset=provenance.get("corePreset"), startedAt=at,
                openaiRecall=provenance.get("openaiRecall") if type(provenance.get("openaiRecall")) is bool else None,
                memoryDestination=provenance.get("memoryDestination"),
                profile=provenance.get("profile"), predecessor=predecessor,
                helperId=helper[0] if helper else None, helperWorkspace=helper[1] if helper else None,
                parentConversationId=parent[0] if parent else None,
                parentTurnId=parent[1] if parent else None,
                executionGrant=provenance.get("executionGrant"),
            )
            self._record_memory_events(
                db, turn_id,
                [{"id": key, "kind": "activated", "channel": "excerpt"} for key in initial_retrieval])

    @staticmethod
    def native_turn(db, conversation_id, turn_id):
        turn = db.execute(
            "SELECT turns.*, activity FROM turns JOIN native_details ON native_details.turn=turns.id "
            "WHERE turns.id=? AND chat=?", (turn_id, conversation_id)
        ).fetchone()
        if turn is None:
            raise KeyError(turn_id)
        return turn

    def update_native(self, scope, conversation_id, turn_id, answer=None, *, activity=None):
        answer, activity = transcript_text(answer), transcript_text(activity, 6000)
        if answer is None and activity is None:
            return
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            turn = self.native_turn(db, conversation_id, turn_id)
            if turn["state"] != "running":
                return
            if answer is not None:
                db.execute("UPDATE turns SET answer=? WHERE id=?", (answer, turn_id))
            if activity is not None:
                db.execute("UPDATE native_details SET activity=? WHERE turn=?", (activity, turn_id))

    def record_steer(self, scope, conversation_id, turn_id, message, *, offset=0):
        """Append a mid-turn steering message to the running turn's record, with
        the answer position it landed at, so it survives a reattach and renders
        in place in the durable transcript."""
        text = clean_text(message, label="Steering message", max_bytes=MAX_MESSAGE_BYTES, strip=False)
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            turn = self.native_turn(db, conversation_id, turn_id)
            if turn["state"] != "running":
                return
            steers = json.loads(turn["steers"] or "[]")
            steers.append({"text": text, "offset": offset})
            db.execute("UPDATE turns SET steers=? WHERE id=?", (json.dumps(steers), turn_id))
        return len(steers)

    def finish_native(self, scope, conversation_id, turn_id, state, answer=None, *, activity=None,
                      error=None, observed=None, capture=None, delegations=None, continuation=None,
                      continuation_snapshot=None):
        if state not in TERMINAL_TURN_STATES:
            raise InputError("Invalid final turn state.")
        if continuation not in (None, "pending"):
            raise InputError("Invalid continuation state.")
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            turn = self.native_turn(db, conversation_id, turn_id)
            if turn["state"] != "running":
                return
            answer = transcript_text(answer) or turn["answer"]
            activity = transcript_text(activity, 6000) or turn["activity"]
            # A pending continuation is written with the terminal state in the
            # same transaction, so a reader that sees this turn finished also
            # sees, in one read, that its continuation is still to run.
            # COALESCE, not overwrite: a later resolution (started/failed) may
            # never erase the snapshot a pending continuation was adopted from.
            db.execute("UPDATE turns SET state=?,answer=?,error=?,continuation=?,"
                       "continuation_snapshot=COALESCE(?,continuation_snapshot) WHERE id=?",
                       (state, answer, transcript_text(error, 2000), continuation,
                        self._continuation_snapshot(continuation_snapshot), turn_id))
            db.execute("UPDATE native_details SET activity=? WHERE turn=?", (activity, turn_id))
            self._note_used(db, turn_id, answer)
            actual: dict = {key: value for key, value in (observed or {}).items()
                            if key in {"runtime", "runtimeName", "provider", "modelProvider", "model", "effort",
                                       "transmittedEffort", "acknowledgedEffort"}
                            and isinstance(value, str) and value.strip()}
            # A memory from this turn also records what it delegated; receiving a
            # subagent's result is not the same as verifying it.
            delegations = [item for item in (delegations or []) if isinstance(item, dict)]
            if delegations:
                actual["delegations"] = delegations
            self.complete_provenance(db, turn_id, **actual)
            # The mycelium holds the agent's experience, not infrastructure
            # failures. Capture complete turns and turns that did substantive
            # work (e.g. a timeout); a request rejected before inference, or an
            # auth/quota failure, did no work and stays in the infrastructure log.
            remember = capture if capture is not None else state == "complete"
            if remember:
                self.queue(db, conversation_id, turn_id, turn["question"], answer, activity)
                if self.memory_processing is not None and answer:
                    self.memory_processing.enqueue(db, turn_id)
        self.wake.set()

    def set_continuation(self, scope, conversation_id, turn_id, state, *, session_id=None, error=None,
                         snapshot=None):
        """Persist one turn's host-owned continuation state and its successor.

        Idempotent and additive: the same state may be recorded again, and a
        successor id once recorded is never cleared by a later failure. A
        bounded ``snapshot`` once written is never cleared either: it is what a
        restart rebuilds the pending continuation from. Only the host writes
        this; ``read`` exposes it per turn as ``continuation``."""
        if state not in (None, "pending", "started", "failed", "awaiting_decision"):
            raise InputError("Invalid continuation state.")
        if session_id is not None and not isinstance(session_id, str):
            raise InputError("Invalid continuation session.")
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            self.native_turn(db, conversation_id, turn_id)
            db.execute("UPDATE turns SET continuation=?, continued_into=COALESCE(?,continued_into), "
                       "continuation_error=?, continuation_snapshot=COALESCE(?,continuation_snapshot) "
                       "WHERE id=?",
                       (state, session_id, transcript_text(error, 2000),
                        self._continuation_snapshot(snapshot), turn_id))

    def record_decision(self, scope, conversation, turn, question, *, continuation=None):
        """Record the host-owned decision one paused checkpoint waits on.

        One row per turn, written once: the answer, the successor and the reason
        a decision was resolved all live on that row, and a reader finds it
        through the turn. The lifecycle event is written in the same
        transaction, so a decision is never announced twice or without the
        question the user is answering.

        ``continuation`` is the bounded snapshot the runtime needs to rebuild the
        paused turn after a restart. It holds no secret and nothing live: only
        the checkpoint digest to verify the sealed handover, the turn's binding,
        and the options it was started with."""
        question = clean_text(question, label="Decision question", max_bytes=4096, strip=False)
        continuation = self._continuation_snapshot(continuation)
        key, at = decision_id(conversation, turn), now()
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            self.native_turn(db, conversation, turn)
            cursor = db.execute(
                "INSERT OR IGNORE INTO pending_decisions"
                "(id,scope,conversation,turn,question,state,created,continuation) "
                "VALUES (?,?,?,?,?,'pending',?,?)", (key, scope, conversation, turn, question, at, continuation))
            if not cursor.rowcount:
                return key  # already recorded for this turn: no second event
            db.execute("UPDATE turns SET continuation='awaiting_decision' WHERE id=?", (turn,))
            self._insert_lifecycle(db, scope, conversation, turn, "checkpoint.decision_requested",
                                   state="awaiting_decision",
                                   detail={"decisionId": key, "question": question})
        return key

    def decision(self, scope, turn):
        """The durable decision for this turn, or None when it never had one."""
        with self.db(scope) as db:
            row = db.execute("SELECT * FROM pending_decisions WHERE scope=? AND turn=?",
                             (scope, turn)).fetchone()
        return self._decision(row) if row is not None else None

    @staticmethod
    def _decision(row):
        return {"id": row["id"], "turnId": row["turn"], "conversationId": row["conversation"],
                "question": row["question"], "state": row["state"], "successorId": row["successor"],
                "message": row["reason"], "createdAt": row["created"]}

    @staticmethod
    def _continuation_snapshot(continuation):
        """One decision's continuation snapshot as bounded stored JSON, or None.

        A caller never reaches this with prose: the runtime supplies only the
        fields it needs to replay, and an oversized or unencodable value is
        refused rather than truncated into a misleading continuation."""
        if continuation is None:
            return None
        if not isinstance(continuation, dict):
            raise InputError("Invalid continuation snapshot.")
        try:
            snapshot = json.dumps(continuation, sort_keys=True, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raise InputError("Invalid continuation snapshot.") from None
        if len(snapshot.encode("utf-8")) > 16 * 1024:
            raise InputError("The continuation snapshot is too large.")
        return snapshot

    def decision_snapshot(self, scope, turn):
        """The continuation snapshot recorded with this turn's decision, or None
        when it never had one (or a store row predates the snapshot)."""
        with self.db(scope) as db:
            row = db.execute("SELECT continuation FROM pending_decisions WHERE scope=? AND turn=?",
                             (scope, turn)).fetchone()
        if row is None or row["continuation"] is None:
            return None
        try:
            snapshot = json.loads(row["continuation"])
        except (TypeError, ValueError):
            return None
        return snapshot if isinstance(snapshot, dict) else None

    def _fail_pending(self, db, scope, chat, turn, reason):
        changed = db.execute(
            "UPDATE turns SET continuation='failed',continuation_error=? "
            "WHERE id=? AND chat=? AND continuation='pending' AND continued_into IS NULL "
            "AND COALESCE(continuation_owner,'host')='host'", (reason, turn, chat))
        if changed.rowcount:
            self._insert_lifecycle(db, scope, chat, turn, "continuation.failed",
                                   state="failed", detail={"reason": reason})

    def fail_unrecoverable(self, scope, chat, turn):
        with self.db(scope) as db:
            self._fail_pending(db, scope, chat, turn,
                               "The host could not restore the checkpoint binding. Review the saved conversation.")

    def pending_continuations(self, scope, *, recovering=False):
        """Every host-owned continuation a restart must re-adopt, oldest first.

        A turn whose continuation is still ``pending`` and whose bounded
        snapshot was recorded is one the host still owes a successor for, and
        the snapshot alone is enough to rebuild and continue it. A caller-owned
        continuation appears nowhere here: its caller starts it, never the
        host. Only startup recovery resolves unreadable snapshots. The restart
        preflight is read-only and requires a usable snapshot."""
        with self.db(scope) as db:
            rows = db.execute(
                "SELECT id, chat, continuation_snapshot FROM turns "
                "WHERE continuation='pending' AND COALESCE(continuation_owner,'host') != 'caller' "
                "ORDER BY rowid").fetchall()
        found = []
        for row in rows:
            try:
                snapshot = json.loads(row["continuation_snapshot"])
            except (TypeError, ValueError, RecursionError):
                snapshot = None
            if isinstance(snapshot, dict):
                found.append({"turnId": row["id"], "conversationId": row["chat"], "snapshot": snapshot})
            elif recovering:
                self.fail_unrecoverable(scope, row["chat"], row["id"])
        return found

    def recoverable_decision(self, scope, conversation):
        """The conversation's still-pending decision the host can rebuild, or None.

        Recovery needs the decision's turn to be the conversation's newest and
        already complete, so nothing superseded the pause, and a continuation
        snapshot the runtime can replay. A claimed (``starting``) decision is
        never recovered: an answer already in flight owns it."""
        with self.db(scope) as db:
            row = db.execute(
                "SELECT pending_decisions.*, turns.state AS turn_state FROM pending_decisions "
                "JOIN turns ON turns.id=pending_decisions.turn "
                "WHERE pending_decisions.scope=? AND pending_decisions.conversation=? "
                "AND pending_decisions.state='pending' "
                "ORDER BY pending_decisions.rowid DESC LIMIT 1", (scope, conversation)).fetchone()
            if row is None:
                return None
            latest = db.execute("SELECT id FROM turns WHERE chat=? ORDER BY rowid DESC LIMIT 1",
                                (conversation,)).fetchone()
            if latest is None or latest["id"] != row["turn"] or row["turn_state"] != "complete":
                return None
        snapshot = self.decision_snapshot(scope, row["turn"])
        if snapshot is None:
            return None
        return {"decision": self._decision(row), "snapshot": snapshot}

    def claim_decision(self, scope, turn, id):
        """Atomically take an unresolved decision for answering.

        pending -> starting, so two callers cannot both start the successor for
        one decision. The row is returned either way: a decision already
        answered is reported, not mistaken for a missing one."""
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM pending_decisions WHERE scope=? AND turn=?",
                             (scope, turn)).fetchone()
            if row is None or row["id"] != id:
                raise InputError("Unknown or stale decision for this checkpoint.")
            if row["state"] == "pending":
                db.execute("UPDATE pending_decisions SET state='starting' WHERE id=?", (id,))
                row = db.execute("SELECT * FROM pending_decisions WHERE id=?", (id,)).fetchone()
            return self._decision(row)

    def mark_decision_answered(self, scope, turn, id, successor, owner="host"):
        """Resolve a claimed decision into its successor, in one transaction.

        Idempotent: an already answered decision reports the successor it has
        rather than starting a second one. The decision row and the turn's own
        continuation are written together, so no reader sees an answered
        decision without the successor turn it names."""
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM pending_decisions WHERE scope=? AND turn=?",
                             (scope, turn)).fetchone()
            if row is None or row["id"] != id:
                raise InputError("Unknown or stale decision for this checkpoint.")
            conversation = row["conversation"]
            self.native_turn(db, conversation, turn)
            if row["state"] == "answered":
                return self._decision(row)
            if row["state"] not in ("pending", "starting"):
                raise InputError("This decision is no longer pending.")
            db.execute("UPDATE pending_decisions SET state='answered',successor=?,reason=NULL,resolved=? "
                       "WHERE id=?", (successor, now(), id))
            db.execute("UPDATE turns SET continuation='started',continued_into=?,continuation_error=NULL "
                       "WHERE id=?", (successor, turn))
            self._insert_lifecycle(db, scope, conversation, turn, "decision.answered",
                                   state="answered", succ_turn=successor, detail={"decisionId": id})
            self._insert_lifecycle(db, scope, conversation, turn, "continuation.started",
                                   state="started", succ_turn=successor, detail={"owner": owner})
            return self._decision(db.execute("SELECT * FROM pending_decisions WHERE id=?",
                                             (id,)).fetchone())

    def mark_decision_cancelled(self, scope, turn, id, reason):
        """Resolve a pending decision with no successor, in one transaction.

        Idempotent for an already cancelled decision; an answered one is not
        cancellable, because its successor is already running."""
        reason = transcript_text(reason, 2000) or "The decision was cancelled."
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM pending_decisions WHERE scope=? AND turn=?",
                             (scope, turn)).fetchone()
            if row is None or row["id"] != id:
                raise InputError("Unknown or stale decision for this checkpoint.")
            conversation = row["conversation"]
            self.native_turn(db, conversation, turn)
            if row["state"] == "cancelled":
                return self._decision(row)
            if row["state"] not in ("pending", "starting"):
                raise InputError("This decision is no longer pending.")
            return self._cancel_pending(db, scope, conversation, turn, id, reason)

    def _cancel_pending(self, db, scope, conversation, turn, id, reason):
        db.execute("UPDATE pending_decisions SET state='cancelled',reason=?,resolved=? WHERE id=?",
                   (reason, now(), id))
        db.execute("UPDATE turns SET continuation='failed',continuation_error=? WHERE id=?",
                   (reason, turn))
        self._insert_lifecycle(db, scope, conversation, turn, "decision.cancelled",
                               state="cancelled", detail={"decisionId": id, "reason": reason})
        self._insert_lifecycle(db, scope, conversation, turn, "continuation.failed",
                               state="failed", detail={"reason": reason})
        return self._decision(db.execute("SELECT * FROM pending_decisions WHERE id=?",
                                         (id,)).fetchone())

    def release_decision(self, scope, turn, id):
        """Return a claimed decision to pending: the start it belonged to
        produced no successor, so it may be answered again."""
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE pending_decisions SET state='pending' WHERE scope=? AND turn=? "
                       "AND id=? AND state='starting'", (scope, turn, id))

    @staticmethod
    def _insert_lifecycle(db, scope, conversation, turn, kind, *, state=None, pred_turn=None,
                          succ_turn=None, detail=None, created=None):
        """Append one observed lifecycle fact inside the caller's transaction.
        Nothing is rewritten later: the log is the order the runtime saw."""
        if kind not in LIFECYCLE_KINDS:
            raise InputError("Invalid lifecycle kind.")
        if detail is not None and not isinstance(detail, dict):
            raise InputError("Invalid lifecycle detail.")
        cursor = db.execute(
            "INSERT INTO lifecycle_events(scope,conversation,turn,pred_turn,succ_turn,kind,state,"
            "detail,created) VALUES (?,?,?,?,?,?,?,?,?)",
            (scope, conversation, turn, pred_turn, succ_turn, kind, state,
             json.dumps(detail, allow_nan=False) if detail else None, created or now()))
        return cursor.lastrowid

    def record_lifecycle(self, scope, conversation, turn, kind, *, state=None, pred_turn=None,
                         succ_turn=None, detail=None, created=None):
        """Record one ordered lifecycle fact about a turn, durable across a
        restart. The turn must exist in this scope, so the log never points at
        a turn a reader cannot resolve."""
        with self.db(scope) as db:
            db.execute("BEGIN IMMEDIATE")
            self.native_turn(db, conversation, turn)
            return self._insert_lifecycle(db, scope, conversation, turn, kind, state=state,
                                          pred_turn=pred_turn, succ_turn=succ_turn, detail=detail,
                                          created=created)

    def lifecycle(self, scope, *, conversation=None, turn=None, after=None, since=None,
                  limit=100, order="asc"):
        """Read the durable lifecycle log for one scope, one page at a time.

        Ordered by sequence, oldest first unless ``order='desc'``. ``after`` is
        an exclusive cursor in that order (a previous page's ``cursor``), and
        ``since`` restricts to events at or after an instant. The response
        carries ``cursor`` and ``more`` so a caller follows the log with no gap
        and no reordering."""
        if order not in ("asc", "desc"):
            raise InputError("Invalid lifecycle order.")
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise InputError("Invalid lifecycle limit.") from None
        if not 1 <= limit <= 1000:
            raise InputError("Invalid lifecycle limit.")
        if after is not None:
            try:
                after = int(after)
            except (TypeError, ValueError):
                raise InputError("Invalid lifecycle cursor.") from None
            if after < 0:
                raise InputError("Invalid lifecycle cursor.")
        if since is not None:
            since = utc_timestamp(since)
        where, params = ["scope=?"], [scope]
        if conversation is not None:
            where.append("conversation=?")
            params.append(conversation)
        if turn is not None:
            where.append("turn=?")
            params.append(turn)
        if after is not None:
            # The bound follows the page direction, so the same cursor value
            # walks the log either way.
            where.append("seq>?" if order == "asc" else "seq<?")
            params.append(after)
        if since is not None:
            where.append("created>=?")
            params.append(since)
        with self.db(scope) as db:
            rows = db.execute(
                f"SELECT * FROM lifecycle_events WHERE {' AND '.join(where)} "
                f"ORDER BY seq {'DESC' if order == 'desc' else 'ASC'} LIMIT ?", (*params, limit + 1)
            ).fetchall()
        more = len(rows) > limit
        events = [{
            "id": row["seq"], "kind": row["kind"], "state": row["state"], "scope": row["scope"],
            "conversationId": row["conversation"], "turnId": row["turn"],
            "predTurnId": row["pred_turn"], "succTurnId": row["succ_turn"], "at": row["created"],
            "detail": json.loads(row["detail"]) if row["detail"] else None,
        } for row in rows[:limit]]
        return {"scope": scope, "order": order, "count": len(events),
                "cursor": events[-1]["id"] if events else after, "more": more, "events": events}

    def retry(self, scope, chat):
        with self.db(scope) as db:
            db.execute("UPDATE outbox SET state='queued',error=NULL WHERE state='failed' AND turn IN "
                       "(SELECT id FROM turns WHERE chat=?)", (chat,))
        self.wake.set()
        return self.read(scope, chat)

    def process(self):
        while not self.stopping.is_set():
            self.wake.clear()
            progressed = False
            try:
                for scope in self.stored_scopes():
                    if self.stopping.is_set():
                        return
                    with activity(self.library, scope):
                        with self.db(scope) as db:
                            item = db.execute("""SELECT outbox.id,body,kind,
                                COALESCE(memory_derivations.snapshot,turn_provenance.snapshot) AS snapshot,
                                memory_derivations.outbox AS derived
                                FROM outbox JOIN turns ON turns.id=outbox.turn
                                LEFT JOIN chat_kinds ON chat_kinds.id=turns.chat
                                LEFT JOIN turn_provenance ON turn_provenance.turn=turns.id
                                LEFT JOIN memory_derivations ON memory_derivations.outbox=outbox.id
                                WHERE outbox.state='queued' ORDER BY outbox.rowid LIMIT 1""").fetchone()
                        if not item:
                            continue
                        progressed = True
                        try:
                            prefix = ("memory-processing" if item["derived"] else
                                      "chatgpt-import" if item["kind"] == "chatgpt-import" else "conversation")
                            provenance = json.loads(item["snapshot"]) if item["snapshot"] is not None else None
                            record = self.library.capture(scope, item["body"], operation_id=item["id"],
                                                          source=prefix + "/" + item["id"], provenance=provenance)
                            with self.db(scope) as db:
                                db.execute("UPDATE outbox SET state='sealed',receipt=?,error=NULL WHERE id=?",
                                           (record["id"], item["id"]))
                        except (ValueError, RuntimeError, OSError, sqlite3.Error) as error:
                            with self.db(scope) as db:
                                db.execute("UPDATE outbox SET state='failed',error=? WHERE id=?", (str(error), item["id"]))
            except (ValueError, RuntimeError, OSError, sqlite3.Error):
                # Leave queued work durable while the data volume is temporarily unavailable.
                progressed = False
            if not progressed:
                self.wake.wait(3)

    def close(self):
        if self.memory_processing is not None:
            self.memory_processing.close()
        self.stopping.set()
        self.wake.set()
        self.worker.join()
        self.lock.close()


def route(handler, target):
    match = ROUTE.fullmatch(target.path)
    if not match:
        return False
    scope, chat, action = match.groups()
    service = handler.server.conversations
    if handler.command == "GET" and not action:
        result = service.read(scope, chat) if chat else service.list(scope)
    elif handler.command == "POST" and not chat:
        result = service.create(scope, handler.body(("title",))["title"])
    elif handler.command == "POST" and action == "turns":
        result = service.send(scope, chat, handler.body(
            ("question", "id"), ("core", "capture", "identityId", "presetId")
        ))
    elif handler.command == "POST" and action == "retry":
        handler.body()
        result = service.retry(scope, chat)
    else:
        raise KeyError(target.path)
    handler.json(200, result)
    return True

"""App-managed instances backed by the native Mycelium memory store."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import threading
import sqlite3
import stat
import subprocess
import sys
import tempfile
import storage_authority as authority
from storage_platform import capacity, check_folder
from storage_authority import coordinated, reading
import unicodedata
from types import SimpleNamespace
from uuid import uuid4

from hooks import env_count

_WINDOWS = sys.platform == "win32"

ID = re.compile(r"[a-f0-9]{32}")
MAX_TEXT_BYTES = 4096
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
# How many recent or matching memories a recall returns by default.
RECENT_LIMIT = env_count("CONTROL_ROOM_RECALL_LIMIT", 16)
CATALOG_ID = 0x43524D31
PROVENANCE_SCHEMA = """CREATE TABLE IF NOT EXISTS memory_provenance (
    id TEXT PRIMARY KEY REFERENCES memories(id), snapshot TEXT NOT NULL
)"""
EXCERPT_PROVENANCE = {
    "scopeId", "origin", "identity", "core", "coreSealed", "runtime", "provider", "modelProvider",
    "model", "effort", "configuredEffort", "transmittedEffort", "acknowledgedEffort",
    "effectiveEffort", "turnId", "startedAt", "completedAt", "messageAt", "ingestedAt",
    "derivedMemory",
}
MANIFEST_KIND = "control-room.mycelium"
MANIFEST_VERSION = 1
# The preview scan is capped so a large volume cannot stall it: it examines at
# most this many candidates and this many bytes of store data, and reports
# `incomplete` when a limit stopped it early (S1). Deeper verification is an
# explicit, unbounded step.
DISCOVER_CANDIDATE_LIMIT = 256
DISCOVER_BYTE_LIMIT = 256 * 1024 * 1024
STORE_FORMAT = "control-room.mycelium.store"
BACKUP_INTERVAL_HOURS = 24 * 7
BACKUP_RETENTION = 3
BACKUP_KINDS = ("scheduled", "manual", "pre-restore", "migration-archive")
QUICKSAVE_SLOT = "quicksave.tar.gz"
AUTO_INTERVAL_HOURS = 24
AUTO_RETENTION_COUNT = 7
AUTO_RETENTION_AGE_HOURS = 720
CHECKPOINT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}")
# Sentinel separating "leave unchanged" from an explicit null in settings updates.
_UNSET = object()

# The writers of a mind's store, exhaustively (contract §6.2). A migration
# quiesces them through the per-mind gate; this list is what the dry-run plan
# reports to the operator.
MIGRATION_WRITERS = (
    "host capture (Library.capture)",
    "background transcript processing (memory_processing)",
    "Dream Mode (dream_work)",
    "Mercury turns (/simple-chat, /native/start)",
)


def _app_version():
    """The installed Control Room distribution version, or None when unpackaged."""
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover - Python 3.7 and older
        return None
    try:
        return version("mycelium-control-room")
    except PackageNotFoundError:
        return None


APP_VERSION = _app_version()
STATE_KINDS = {
    "chat": ("chat-", ".sqlite3"),
    "workbench": ("workbench-", ".sqlite3"),
    "plan": ("dream-plan-", ".json"),
}


class InputError(ValueError):
    pass


class ReadOnlyError(PermissionError):
    pass


def clean_text(value, *, label, max_bytes, strip=True):
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{label} must be a nonempty string.")
    value = value.strip() if strip else value
    try:
        length = len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise InputError(f"{label} must contain valid Unicode.") from error
    if length > max_bytes:
        raise InputError(f"{label} may contain at most {max_bytes} UTF-8 bytes.")
    return value


def clean_name(value):
    name = clean_text(value, label="Name", max_bytes=120)
    if any(unicodedata.category(c).startswith("C") or c in "/\\" for c in name):
        raise InputError("Name may not contain control characters or path separators.")
    if name in {".", ".."}:
        raise InputError("Choose a descriptive name for this mind.")
    return name


def name_key(name):
    return unicodedata.normalize("NFKC", name).casefold()


def mind_slug(name):
    """Directory name for a mind: the NFKC-casefolded key transliterated to [a-z0-9-]."""
    ascii_key = unicodedata.normalize("NFKD", name_key(name)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_key).strip("-") or "mind"


def file_digest(path, *, chunk=1024 * 1024):
    digest = sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def checked_path(path):
    path = Path(os.path.abspath(path))
    if path != path.resolve():
        raise ValueError("Paths must be canonical and contain no symlinks.")
    return path


def _open_catalog(owner, catalog, expected):
    """Only initialization may create a catalog."""
    owner.check()
    if authority.identity(checked_database(catalog)) != expected:
        raise InputError("The Control Room catalog changed on disk.")
    return sqlite3.connect(catalog.as_uri() + "?mode=rw", uri=True)


def ensure_catalog(db):
    """Create the registry schema, migrating an existing catalog in place.

    One function so that hand-built catalogs mirror the product schema instead
    of drifting from it."""
    db.execute(f"PRAGMA application_id = {CATALOG_ID}")
    db.execute("""CREATE TABLE IF NOT EXISTS mycelia (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, normalized_name TEXT NOT NULL UNIQUE
    )""")
    stored = {row[1] for row in db.execute("PRAGMA table_info(mycelia)")}
    for column, declaration in (("layout", "TEXT NOT NULL DEFAULT 'legacy'"),
                                ("slug", "TEXT"), ("manifest_fingerprint", "TEXT")):
        if column not in stored:
            db.execute(f"ALTER TABLE mycelia ADD COLUMN {column} {declaration}")
    db.execute("""CREATE TABLE IF NOT EXISTS identities (
        id TEXT PRIMARY KEY, name TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS identity_bindings (
        scope TEXT PRIMARY KEY REFERENCES mycelia(id), identity TEXT NOT NULL REFERENCES identities(id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS personal_ai (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        scope TEXT NOT NULL UNIQUE REFERENCES mycelia(id),
        source_scope TEXT REFERENCES mycelia(id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS storage_settings (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        mycelium_root TEXT, backup_root TEXT, backup_interval_hours INTEGER,
        backup_retention INTEGER, volume_dev INTEGER, volume_ino INTEGER, updated TEXT,
        backup_dev INTEGER, backup_ino INTEGER,
        auto_enabled INTEGER, auto_interval_hours INTEGER, auto_retention_count INTEGER,
        auto_retention_age_hours INTEGER, auto_retention_bytes INTEGER
    )""")
    stored = {row[1] for row in db.execute("PRAGMA table_info(storage_settings)")}
    for column in ("volume_dev", "volume_ino", "backup_dev", "backup_ino",
                   "auto_enabled", "auto_interval_hours", "auto_retention_count",
                   "auto_retention_age_hours", "auto_retention_bytes"):
        if column not in stored:
            db.execute(f"ALTER TABLE storage_settings ADD COLUMN {column} INTEGER")
    db.execute("""CREATE TABLE IF NOT EXISTS backup_directories (
        path TEXT PRIMARY KEY, dev INTEGER NOT NULL, ino INTEGER NOT NULL, marker TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS backup_attempt (
        mind TEXT PRIMARY KEY, kind TEXT NOT NULL, started TEXT NOT NULL, state TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS backup_index (
        mind TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL,
        created TEXT NOT NULL, bytes INTEGER NOT NULL, verified TEXT, sha256 TEXT,
        PRIMARY KEY (mind, path)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS storage_journal (
        id TEXT PRIMARY KEY, mind TEXT, operation TEXT, state TEXT NOT NULL,
        detail TEXT, created TEXT NOT NULL, updated TEXT NOT NULL
    )""")


def checked_database(path):
    for candidate in (path, *(Path(f"{path}{suffix}") for suffix in ("-journal", "-wal", "-shm"))):
        checked_path(candidate)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Invalid Control Room database file.")
    return path


class CaptureTransaction:
    """Join the native write helpers to one outer SQLite transaction."""

    def __init__(self, db):
        self.db = db

    def execute(self, statement, parameters=()):
        return self.db.execute(statement, parameters)

    def commit(self):
        # retrieval.setup commits on its own when used outside of capture.
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        # The outer transaction rolls back on any failed native write.
        return False


class Library:
    def __init__(self, root, source, attachments=(), mycelium_root=None):
        self.root = checked_path(root)
        requested_root = None if mycelium_root is None else checked_path(mycelium_root)
        source = checked_path(source)
        self.source = source
        if self.root == source or source in self.root.parents or self.root in source.parents:
            raise ValueError("The data directory must be separate from the memory source code.")
        markers = (p / ".git" for p in (self.root, *self.root.parents))
        if any(marker.is_file() or (marker / "HEAD").is_file() for marker in markers):
            raise ValueError("The data directory must be outside repositories.")
        if not (source / "mycelium" / "store.py").is_file():
            raise ValueError("The configured memory source directory is missing the native store code.")

        sys.path.insert(0, str(source))
        previous_bytecode_setting = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            from mycelium import memory, retrieval, store
            try:
                from mycelium import associations
            except ImportError:  # Older checkouts may predate the association ledger.
                associations = None
        finally:
            sys.dont_write_bytecode = previous_bytecode_setting
            sys.path.pop(0)
        for module in (memory, retrieval, store):
            if source not in Path(module.__file__).resolve().parents:
                raise ValueError("The modules must come from the configured memory source.")
        if associations is not None and source not in Path(associations.__file__).resolve().parents:
            raise ValueError("The modules must come from the configured memory source.")
        self.store_type = store.Store
        self.retrieval = retrieval
        self.associations = associations
        self.cell_bytes = memory.MAX_BYTES
        self.base_reader = memory.READER
        self.cell_reader = getattr(memory, "BIT_READER", memory.READER)
        self.cell_max_bytes = getattr(memory, "CELL_MAX_BYTES", memory.MAX_BYTES)
        self.attachments = {}
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_folder(self.root)
        if not _WINDOWS and (self.root.stat().st_mode & 0o077 or self.root.stat().st_uid != os.geteuid()):
            raise ValueError("The data directory must be private to its owner (chmod 700).")
        self.catalog = checked_database(self.root / "control-room.sqlite3")
        self._bind_storage(requested_root)
        from memory_access import MemoryAccess
        self.memory_access = MemoryAccess(self.catalog, connect=self._catalog_db)
        self._attach_snapshots(attachments, source, memory)

    def _bind_storage(self, requested_root=None):
        self._owner = authority.acquire(self.root)
        with self._owner.barrier.enter(True):
            self._initialize(requested_root)

    def _initialize(self, requested_root):
        if self.catalog.exists():
            with closing(sqlite3.connect(self.catalog.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA application_id").fetchone()[0] != CATALOG_ID:
                    raise ValueError("The data directory does not contain a Control Room catalog.")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='installation'").fetchone():
                    row = db.execute("SELECT token,location FROM installation WHERE singleton=1").fetchone()
                    if (not row or not isinstance(row[0], str) or not ID.fullmatch(row[0])
                            or row[1] != json.dumps([self._owner.directory, authority.identity(self.catalog)])):
                        raise InputError("This catalog belongs to another installation. Explicit recovery is required.")
        elif any(item != self._owner.lock for item in self.root.iterdir()):
            raise ValueError("Choose an empty directory for Control Room data.")
        with closing(sqlite3.connect(self.catalog)) as db, db:
            ensure_catalog(db)
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS installation (singleton INTEGER PRIMARY KEY, token TEXT, location TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS store_bindings (scope TEXT PRIMARY KEY, binding TEXT NOT NULL)")
            location = json.dumps([self._owner.directory, authority.identity(self.catalog)])
            db.execute("INSERT OR IGNORE INTO installation VALUES (1,?,?)", (uuid4().hex, location))
            self._token, recorded = db.execute("SELECT token,location FROM installation WHERE singleton=1").fetchone()
            if recorded != location:
                raise InputError("This catalog belongs to another installation. Explicit recovery is required.")
            self._catalog_db = partial(_open_catalog, self._owner, self.catalog, authority.identity(self.catalog))
        # Precedence (contract §5.2): the catalog's recorded root wins, then the
        # `--mycelium-root` flag, then the legacy default of M == D.
        stored = self._stored_mycelium_root()
        self.volume_error = None
        effective = stored[0] if stored else requested_root
        if stored is not None:
            try:
                effective = checked_path(effective)
            except ValueError:
                # A recorded root that is no longer a plain directory (a symlink,
                # say) is reported, never silently dereferenced (conflict C6).
                self.volume_error = ("The recorded Mycelium directory is not a plain directory. "
                                     "Reconnect the original volume before writing memory.")
                effective = stored[0]
        self.mycelium_root = self.root if effective is None else effective
        self._validate_mycelium_root(self.mycelium_root)
        self._protect(self.mycelium_root)
        if not stored and self.mycelium_root != self.root:
            if _WINDOWS:
                raise InputError("Independent live storage on Windows requires ACL and directory sync qualification.")
            check_folder(self.mycelium_root if self.mycelium_root.exists() else self.mycelium_root.parent)
        info = self._mount_mycelium_root(stored)
        if not self.volume_error and self.mycelium_root != self.root:
            try:
                self._claim(self.mycelium_root, upgrade=stored is not None)
            except (OSError, ValueError) as error:
                self.volume_error = str(error)
            else:
                if info is not None:
                    self._record_volume(self.mycelium_root, info)
        # First upgrade of a trusted catalog. Never re-pin a missing or
        # replaced registration on a subsequent startup. A catalog predating the
        # enrollment marker is enrolled here, in place and without data loss,
        # and the durable retirement evidence an older release never wrote is
        # backfilled from its own journal in the same transaction (MA-4).
        #
        # A refused first configuration is transactional (A4): when it named a
        # fresh `M` and the ownership claim failed, no volume identity was
        # recorded above, and neither the enrollment marker nor the retirement
        # backfill may be written, so the installation is untouched.
        refused_first_configuration = (
            stored is None and self.mycelium_root != self.root and self.volume_error is not None)
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            enrolled = db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_enrolled'").fetchone()
            retired = db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_retirement'").fetchone()
            if (not enrolled or not retired) and not refused_first_configuration:
                if not enrolled:
                    for scope, in db.execute("SELECT id FROM mycelia"):
                        try:
                            self._pin(db, scope)
                        except (OSError, ValueError, sqlite3.DatabaseError):
                            continue  # Remain unavailable until explicit recovery.
                    db.execute("CREATE TABLE storage_enrolled (version INTEGER)")
                    db.execute("INSERT INTO storage_enrolled VALUES (1)")
                from storage_migration import backfill_retirements
                backfill_retirements(db)

    def _attach_snapshots(self, attachments, source, memory):
        used_names = {name_key(item["name"]) for item in self.list()}
        for attachment in attachments:
            raw_name, separator, raw_path = attachment.partition("=")
            if not separator or not Path(raw_path).is_absolute():
                raise InputError("Use --attach 'Name=/absolute/path-to-snapshot.sqlite3'.")
            name = clean_name(raw_name)
            path = checked_database(Path(raw_path))
            if any(path.is_relative_to(base) for base in self.protected_roots()):
                raise InputError("Attach an offline copy outside Control Room data and the memory source code.")
            if name_key(name) in used_names:
                raise InputError("Each attached memory store needs a unique name.")
            snapshot_id = sha256(path.as_uri().encode("ascii")).hexdigest()[:32]
            if snapshot_id in self.attachments:
                raise InputError("The snapshot is already attached.")
            fingerprint = self.fingerprint(path)
            with self.open_snapshot(path, fingerprint) as snapshot:
                self.validate_snapshot(snapshot, {memory.READER, self.cell_reader})
            self.attachments[snapshot_id] = (name, path, fingerprint)
            used_names.add(name_key(name))

    def access_journal(self):
        """The private rolling journal of cell access events for this library."""
        if not hasattr(self, "_access_journal"):
            from access_journal import AccessJournal
            self._access_journal = AccessJournal(self.root)
        return self._access_journal

    @staticmethod
    def card_revision(preset_id, sealed_at=None):
        """Opaque attribution token naming a card and its seal state."""
        return f"{preset_id}@{sealed_at or 'unsealed'}"

    def _record_access(self, instance_id, cell_id, access_origin, attribution=None):
        if attribution is None:
            attribution = {}
        if not isinstance(attribution, dict):
            raise TypeError("attribution must be a dict or None")
        allowed = {"turn_id", "workspace", "task_or_session_id", "core_card_revision"}
        unknown = set(attribution) - allowed
        if unknown:
            raise TypeError(f"Unknown attribution fields: {sorted(unknown)}")
        for key, value in attribution.items():
            if value is not None and not isinstance(value, str):
                raise TypeError(f"attribution {key} must be a string or None")
        return self.access_journal().record(
            instance_id, cell_id, access_origin, **attribution)

    def _record_lookup(self, instance_id, request_id, *, access_ids, telemetry,
                       attribution=None):
        """Journal one lookup's selection facts; included_count stays None
        here — whether results enter a context is the caller's stage."""
        return self.access_journal().record_lookup(
            instance_id, request_id, access_ids=access_ids,
            returned=telemetry["results"], candidate_count=telemetry["candidate_count"],
            retrieval_version=telemetry["version"], attribution=attribution)

    def _record_outbound(self, instance_id, access_id, outbound_request_id, stage,
                         outcome, *, destination_id=None, grant_revision=None,
                         policy_decision=None, attribution=None):
        return self.access_journal().record_outbound(
            instance_id, access_id, outbound_request_id, stage, outcome,
            destination_id=destination_id, grant_revision=grant_revision,
            policy_decision=policy_decision, attribution=attribution)

    @staticmethod
    def fingerprint(path):
        checked_database(path)
        if any(Path(f"{path}{suffix}").exists() for suffix in ("-journal", "-wal", "-shm")):
            raise InputError("Attach a checkpointed offline copy without SQLite sidecar files.")
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    @contextmanager
    def open_snapshot(self, path, fingerprint):
        if self.fingerprint(path) != fingerprint:
            raise InputError("The attached snapshot changed. Restart Control Room with a fresh offline copy.")
        # Store.__init__ runs schema DDL. Bind native recall to an immutable
        # connection without running that writable constructor on the snapshot.
        store = self.store_type.__new__(self.store_type)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA query_only = ON")
            store.db = db
            yield store

    @staticmethod
    def validate_snapshot(store, reader):
        tables = {
            row["name"] for row in store.db.execute(
                "SELECT name FROM pragma_table_list WHERE schema = 'main' AND type = 'table'"
            )
        }
        if not {"memories", "links"} <= tables:
            raise InputError("The file is not a compatible memory snapshot.")
        store.db.execute(
            "SELECT id, reader, weights, weight_hash, payload_hash, length, cluster, "
            "event_time, added_time, source FROM memories LIMIT 0"
        )
        store.db.execute("SELECT src, dst, relation FROM links LIMIT 0")
        if "descriptors" in tables:
            store.db.execute("SELECT id, term FROM descriptors LIMIT 0")
        readers = (reader,) if isinstance(reader, str) else tuple(reader)
        if store.db.execute(
                "SELECT 1 FROM memories WHERE reader NOT IN (" + ",".join("?" for _ in readers) + ") LIMIT 1",
                readers).fetchone():
            raise InputError("The configured memory reader cannot open this snapshot.")

    # --- storage resolution (contract §5.1) ----------------------------------

    @contextmanager
    def operation(self, *, exclusive=True):
        """Serialize lifecycle changes across every Library for this catalog."""
        with self._owner.barrier.enter(exclusive):
            with closing(self._catalog_db()) as db:
                row = db.execute("SELECT token FROM installation WHERE singleton=1").fetchone()
                if row != (self._token,):
                    raise InputError("The installation identity changed.")
            yield

    def _layout_row(self, scope):
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a valid mind.")
        with closing(self._catalog_db()) as db:
            row = db.execute("SELECT layout, slug FROM mycelia WHERE id=?", (scope,)).fetchone()
        if row is None or row == ("legacy", None):
            return row
        if row[0] != "manifest" or not isinstance(row[1], str) or not re.fullmatch("[a-z0-9-]+", row[1]):
            raise InputError("Invalid catalog layout. Storage recovery is required.")
        return row

    def protected_roots(self):
        backup = self.storage_settings()["backupRoot"]
        roots = {self.root, self.source, self.mycelium_root,
                 Path(backup) if backup else self.mycelium_root / "backups"}
        # Changing policy leaves earlier archives in place across restarts.
        for row in self.backup_index():
            path = Path(row["path"])
            if path.is_absolute() and path.parent.name == row["mind"]:
                roots.add(path.parent.parent)
        return tuple(roots)

    def bind_workspaces(self, registry):
        with self.operation(), registry.lock:
            if self._owner.workspaces is not None and self._owner.workspaces is not registry:
                raise InputError("This installation already has a workspace registry.")
            registry.protect(self.protected_roots())
            self._owner.workspaces = registry

    @staticmethod
    def _overlap(first, second):
        return first.is_relative_to(second) or second.is_relative_to(first)

    def _protect(self, path, dry_run=False):
        registry = self._owner.workspaces
        if registry is not None:
            registry.protect((path,), dry_run=dry_run)

    def _claim(self, root, *, upgrade=False):
        """An exclusive, persistent claim. A foreign root is preview-only."""
        claim = checked_database(root / ".control-room-owner")
        expected = json.dumps([self._token, authority.identity(root)])
        if not claim.exists():
            if upgrade:
                with closing(self._catalog_db()) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_enrolled'").fetchone():
                        raise InputError("Missing Mycelium ownership record. Recovery required.")
            elif any(root.iterdir()):
                raise InputError("This directory contains existing data. Explicit attachment required.")
            with claim.open("x", encoding="utf-8") as handle:
                handle.write(expected)
                handle.flush()
                os.fsync(handle.fileno())
            self._fsync_directory(root)
        if claim.read_text(encoding="utf-8") != expected:
            raise InputError("This Mycelium root belongs to another installation.")

    def _check_root(self):
        stored = self._stored_mycelium_root()
        if stored is None and self.mycelium_root == self.root:
            self.volume_error = None
            return
        try:
            if stored is None or stored[0] != self.mycelium_root:
                raise InputError("The configured Mycelium root changed. Reopen the installation.")
            try:
                root = checked_path(stored[0])
                check_folder(root)
                self._check_private(root.stat())
            except (OSError, ValueError):
                # A missing, unmounted or substituted `M` reports the designed
                # action, never a raw errno (A2).
                raise InputError("The Mycelium directory is not available. Reconnect the volume "
                                 "that holds the minds before writing memory.") from None
            if authority.identity(root) != stored[1:]:
                raise InputError("The Mycelium volume changed. Reconnect the original.")
            claim = checked_database(root / ".control-room-owner")
            try:
                recorded = claim.read_text(encoding="utf-8")
            except OSError:
                recorded = None
            if recorded != json.dumps([self._token, stored[1:]]):
                raise InputError("The Mycelium ownership record is missing or does not match. "
                                 "Reconnect the original volume; recovery is required.")
        except (OSError, ValueError) as error:
            self.volume_error = str(error)
            raise InputError(self.volume_error) from error
        self.volume_error = None

    @staticmethod
    def _store_binding(layout, slug, identity, directory, path):
        """The recorded location of one mind's store, exactly as the catalog stores it.

        A pure function of the layout, the mind and the paths, so a relocation can
        compute the destination binding before the settings root has moved."""
        return json.dumps([layout, slug, identity,
                           authority.identity(directory), authority.identity(path)])

    def _binding(self, db, scope):
        row = db.execute("""SELECT m.layout,m.slug,m.manifest_fingerprint,b.identity
            FROM mycelia m LEFT JOIN identity_bindings b ON m.id=b.scope WHERE m.id=?""", (scope,)).fetchone()
        if not row or not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Unknown mind.")
        layout, slug, fingerprint, identity = row
        if identity is not None and (not isinstance(identity, str) or not ID.fullmatch(identity) or not self._identity(db, scope)
                or db.execute("SELECT COUNT(*) FROM identity_bindings WHERE identity=?", (identity,)).fetchone()[0] != 1):
            raise InputError("Conflicting permanent mind identity.")
        if layout == "manifest" and isinstance(slug, str) and re.fullmatch("[a-z0-9-]+", slug):
            self._check_root()
            directory = checked_path(self.mycelium_root / slug)
            self._check_private(directory.stat())
            if self.mycelium_root == self.root:
                raise InputError("Manifest minds require the recorded independent Mycelium root.")
            if directory.stat().st_dev != self.mycelium_root.stat().st_dev:
                raise InputError("The mind directory is on another volume.")
            manifest = checked_database(directory / "manifest.json")
            raw = manifest.read_bytes()
            data = self._parse_manifest(raw)
            if (data["id"] != scope or data["identity"]["id"] != identity
                    or sha256(raw).hexdigest() != fingerprint):
                raise InputError("The manifest does not match the catalog binding.")
            path = directory / "store.sqlite3"
        elif layout == "legacy" and slug is None and fingerprint is None:
            directory = self.root
            path = directory / f"{scope}.sqlite3"
        else:
            raise InputError("Invalid storage registration.")
        checked_database(path)
        if not path.is_file() or path.stat().st_dev != directory.stat().st_dev:
            raise InputError("The registered memory store is missing or on another volume.")
        return self._store_binding(layout, slug, identity, directory, path)

    def _pin(self, db, scope):
        binding = self._binding(db, scope)
        db.execute("INSERT OR REPLACE INTO store_bindings VALUES (?,?)", (scope, binding))

    @staticmethod
    def _parse_manifest(raw):
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("kind") != MANIFEST_KIND
                or type(data.get("version")) is not int or data["version"] != MANIFEST_VERSION):
            raise InputError("Invalid or unsupported Mycelium manifest.")
        store, identity = data.get("store"), data.get("identity")
        if (not isinstance(identity, dict) or not isinstance(store, dict)
                or not isinstance(data.get("id"), str) or not ID.fullmatch(data["id"])
                or not isinstance(identity.get("id"), str) or not ID.fullmatch(identity["id"])
                or not isinstance(identity.get("name"), str) or not identity["name"].strip()
                or store.get("path") != "store.sqlite3" or store.get("engine") != "sqlite"
                or store.get("format") != STORE_FORMAT):
            raise InputError("Unsupported store format or invalid mind identity.")
        return data

    # --- Mycelium root configuration and volume guard (contract §3.1, §5.4) --

    def _stored_mycelium_root(self):
        """The root recorded in the catalog, with its durable volume identity."""
        with closing(self._catalog_db()) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_settings'"
            ).fetchone():
                return None
            row = db.execute(
                "SELECT mycelium_root, volume_dev, volume_ino FROM storage_settings WHERE singleton=1"
            ).fetchone()
        if row is None or not row[0]:
            return None
        return Path(row[0]), row[1], row[2]

    def _validate_mycelium_root(self, path):
        """The static invariants of `M`; M == D keeps the legacy single check."""
        if path == self.root:
            return
        if path == self.source or self.source in path.parents or path in self.source.parents:
            raise ValueError("The Mycelium directory must be separate from the memory source code.")
        if path in self.root.parents or self.root in path.parents:
            raise ValueError("The Mycelium directory must not contain the data directory or sit inside it.")
        if any((p / ".git").is_file() or ((p / ".git") / "HEAD").is_file() for p in (path, *path.parents)):
            raise ValueError("The Mycelium directory must be outside repositories.")

    @staticmethod
    def _directory_info(path):
        try:
            info = path.stat()
        except OSError:
            return None
        return info if stat.S_ISDIR(info.st_mode) else None

    @staticmethod
    def _check_private(info):
        if not _WINDOWS and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
            raise ValueError("The Mycelium directory must be private to its owner (chmod 700).")

    def _record_volume(self, path, info):
        """Persist the effective root and its `(st_dev, st_ino)` identity durably."""
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._catalog_db()) as db, db:
            db.execute("""INSERT INTO storage_settings (singleton, mycelium_root, volume_dev, volume_ino, updated)
                VALUES (1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET mycelium_root=excluded.mycelium_root,
                volume_dev=excluded.volume_dev, volume_ino=excluded.volume_ino, updated=excluded.updated""",
                (str(path), info.st_dev, info.st_ino, now))

    def _mount_mycelium_root(self, stored):
        """Create or verify `M`; return its `stat` for a first configuration.

        A root this installation already recorded is never recreated: a missing
        or substituted directory sets `volume_error` so every write refuses
        (contract §5.4, decision D9). A first configuration returns the new
        directory's `stat` and records nothing itself: the caller persists the
        volume identity only after the ownership claim succeeds, so a refused
        first configuration leaves no partial record (A4)."""
        if self.volume_error or self.mycelium_root == self.root:
            return None
        if stored is not None and stored[0] == self.mycelium_root:
            recorded_dev, recorded_ino = stored[1], stored[2]
            info = self._directory_info(self.mycelium_root)
            if info is None:
                self.volume_error = ("The Mycelium directory is not available. Reconnect the volume "
                                     "that holds the minds before writing memory.")
                return None
            if (info.st_dev, info.st_ino) != (recorded_dev, recorded_ino):
                self.volume_error = ("The Mycelium directory is not the volume this installation "
                                     "recorded. Reconnect the original volume before writing memory.")
                return None
            try:
                self._check_private(info)
                check_folder(self.mycelium_root)
            except ValueError as error:
                self.volume_error = str(error)
            return None
        info = self._directory_info(self.mycelium_root)
        if info is None:
            self.mycelium_root.mkdir(mode=0o700)
            info = self.mycelium_root.stat()
        self._check_private(info)
        return info

    def require_volume(self, scope=None):
        if scope is None:
            self._check_root()
            return
        try:
            with closing(self._catalog_db()) as db:
                pending = db.execute("SELECT operation,state FROM storage_journal WHERE mind=? AND state!='done'",
                                     (scope,)).fetchall()
                verifying = (self._owner.barrier.writer == threading.get_ident()
                             and getattr(self, "_verifying", None) == scope)
                if pending and not (verifying and pending in ([("migrate", "switched")], [("restore", "switched")])):
                    raise InputError("An incomplete storage operation requires recovery.")
                pinned = db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone()
                if not pinned or pinned[0] != self._binding(db, scope):
                    raise InputError("The registered store or identity changed. Recovery required.")
                if not pending:
                    # Consults the durable retirement evidence as well as the
                    # journal, so a deleted `migrate` done row cannot make a
                    # retired source look clean (MA-5).
                    from storage_migration import check_retired
                    check_retired(self, db, scope)
        except (OSError, ValueError, sqlite3.DatabaseError) as error:
            raise InputError(str(error)) from error

    @contextmanager
    def quiesce(self, scope):
        with self.operation():
            self.require_volume(scope)
            yield

    def storage_settings(self):
        row = None
        with closing(self._catalog_db()) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_settings'"
            ).fetchone():
                row = db.execute("""SELECT mycelium_root, backup_root, backup_interval_hours,
                    backup_retention, volume_dev, volume_ino, backup_dev, backup_ino, updated,
                    auto_enabled, auto_interval_hours, auto_retention_count,
                    auto_retention_age_hours, auto_retention_bytes
                    FROM storage_settings WHERE singleton=1""").fetchone()
        settings = dict.fromkeys(
            ("myceliumRoot", "backupRoot", "backupIntervalHours", "backupRetention",
             "volumeDev", "volumeIno", "backupDev", "backupIno", "updated",
             "autoEnabled", "autoIntervalHours", "autoRetentionCount",
             "autoRetentionAgeHours", "autoRetentionBytes"))
        if row:
            settings.update(dict(zip(settings, row)))
        return settings

    def registered_ids(self):
        """Every registered mind's id, whether or not its store is usable."""
        with closing(self._catalog_db()) as db:
            return [row[0] for row in db.execute("SELECT id FROM mycelia ORDER BY id")]

    @reading
    def storage_minds(self):
        """Every registered mind with its layout, path and availability, for Settings."""
        with closing(self._catalog_db()) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    mycelia.manifest_fingerprint, identities.name
                FROM mycelia LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                LEFT JOIN identities ON identities.id=identity_bindings.identity
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
            # The archived copy of a mind's retired legacy store, so a deleted or
            # substituted archive is visible instead of silent (audit MA-1).
            archived = {mind: (path, size, digest) for mind, path, size, digest in db.execute(
                "SELECT mind, path, bytes, sha256 FROM backup_index WHERE kind='migration-archive'")}
            retirements = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_retirement'").fetchone():
                from storage_migration import retired_detail
                for scope, in db.execute("SELECT scope FROM storage_retirement"):
                    retirements[scope] = retired_detail(db, scope)
        unavailable = {item["id"]: item for item in self.scan_anomalies()}
        active = self.personal_ai()
        result = []
        for scope, store_name, layout, slug, _fingerprint, identity_name in rows:
            path = self._registered_path(scope)
            issue = unavailable.get(scope, {})
            identity = self._identity_row(scope)
            exists = not issue and path.is_file() and bool(identity)
            legacy = self.root / f"{scope}.sqlite3"
            migration = self._journal_row(scope, "migrate") if layout == "manifest" else None
            retirement = retirements.get(scope)
            retired = retirement or (migration and migration["state"] == "done")
            retirement = retirement or (migration["detail"] if retired and migration else None)
            recorded = archived.get(scope)
            archive_state = archive_available = archive_problem = None
            if recorded:
                # Digest, not size alone: a same-size substitution must read as
                # diverged rather than as a healthy archive (audit MA-1).
                from storage_backup import migration_archive_state
                archive_state = migration_archive_state(self, scope, {
                    "path": recorded[0], "bytes": recorded[1], "sha256": recorded[2]})
                archive_available = archive_state == "verified"
                archive_problem = None if archive_available else (
                    "missing" if archive_state == "unavailable" else "diverged")
            elif retirement and retirement.get("archive"):
                archive_state = archive_problem = "unindexed"
            archive = str(recorded[0]) if recorded else (
                retirement.get("archive") if retirement else None)
            retired_source = str(legacy) if retired else None
            retired_state = None
            if retirement:
                recorded = retirement.get("sourceId")
                try:
                    retired_state = "verified" if (
                        isinstance(recorded, (list, tuple))
                        and authority.identity(Path(retirement["source"])) == tuple(recorded)
                    ) else "diverged"
                except (OSError, ValueError, TypeError):
                    retired_state = "missing"
            result.append({
                "id": scope, "name": identity_name or store_name, "layout": self.layout(scope),
                "identity": identity, "problem": issue.get("error") or issue.get("kind"),
                "active": bool(active and active["id"] == scope),
                "slug": slug, "path": str(path), "available": exists,
                "bytes": path.stat().st_size if exists else 0,
                "manifest": exists and self.manifest_path(scope) is not None,
                # A migrated mind whose legacy file was not yet archived (§6.8).
                "leftover": str(legacy) if layout == "manifest" and legacy.is_file() and not retired else None,
                "retiredSource": retired_source, "retiredSourceState": retired_state,
                # The published archive of that retired source, and whether its
                # bytes are still there: "missing" or "diverged" when not (MA-1).
                "archive": archive, "archiveAvailable": archive_available,
                "archiveState": archive_state, "archiveProblem": archive_problem,
            })
        return result

    @reading
    def storage_status(self):
        """The Settings storage summary (contract §5.3)."""
        try:
            self._check_root()
        except InputError:
            pass
        from storage_backup import status
        minds = self.storage_minds()
        backups = status(self, registered=minds)
        return {
            "roots": {
                "data": str(self.root),
                "mycelium": str(self.mycelium_root),
                "legacy": self.mycelium_root == self.root,
            },
            "settings": self.storage_settings(),
            "volume": {"ok": self.volume_error is None, "error": self.volume_error},
            "minds": minds,
            "incompleteSetup": [p.name for p in self.root.glob(".setup-*")],
            "backups": backups,
            "journal": [{key: item[key] for key in ("mind", "operation", "state", "updated")}
                        for item in self.journal()],
        }

    @coordinated
    def set_mycelium_root(self, path, *, dry_run=False):
        """Validate and set `M` (contract §3.1, §5.3): dry-run first, never migrating."""
        if not isinstance(path, str) or not path.strip():
            raise InputError("Enter the folder that will hold the Mycelium minds.")
        try:
            target = checked_path(Path(path).expanduser())
        except ValueError as error:
            raise InputError("Choose a real folder, not a symlink, for the Mycelium directory.") from error
        if not Path(path).expanduser().is_absolute():
            raise InputError("Use an absolute path for the Mycelium directory.")
        self._check_root()
        self._validate_mycelium_root(target)
        if target != self.root and _WINDOWS:
            raise InputError("Independent live storage on Windows requires ACL and directory sync qualification.")
        self._protect(target, dry_run=True)
        manifest_minds = [row for row in self.storage_minds() if row["layout"] == "manifest"]
        stranded = [row["name"] for row in manifest_minds]
        relocating = [row["id"] for row in manifest_minds]
        probe = target if target.is_dir() else target.parent
        filesystem = check_folder(probe)
        if target.exists():
            if not target.is_dir():
                raise InputError("Choose a directory for mind storage.")
            self._check_private(target.stat())
            if target != self.root and target != self.mycelium_root and any(target.iterdir()):
                owner = checked_database(target / ".control-room-owner")
                if (not owner.is_file() or owner.read_text(encoding="utf-8") !=
                        json.dumps([self._token, authority.identity(target)])):
                    raise InputError("Nonempty folder. Preview existing minds or select an empty private folder.")
        free_bytes = capacity(probe)
        plan = {
            "filesystem": filesystem, "dryRun": bool(dry_run), "myceliumRoot": str(target), "previous": str(self.mycelium_root),
            "legacy": target == self.root, "exists": target.is_dir(), "freeBytes": free_bytes,
            "mindsToMigrate": stranded, "mindsToRelocate": relocating,
        }
        if target == self.mycelium_root:
            return {**plan, "changed": False}
        if dry_run:
            return {**plan, "changed": False}
        if relocating and target == self.root:
            raise InputError("Manifest minds cannot be relocated into the data directory. "
                             "Choose a separate Mycelium directory.")
        if any(row["state"] != "done" for row in self.journal()):
            raise InputError("Recover incomplete storage operations first.")
        configured = self.storage_settings()["backupRoot"]
        if configured and target != self.root and self._overlap(Path(configured), target):
            raise InputError("The Mycelium and external backup directories must be separate.")
        self._protect(target)
        if target != self.root:
            info = self._directory_info(target)
            if info is None:
                target.mkdir(mode=0o700)
                info = target.stat()
            self._check_private(info)
            self._claim(target)
            # Copy every registered manifest mind while `M` is still the old root,
            # publish each copy in place, then move the settings root and every
            # binding in one catalog transaction. The source directories stay in
            # place; only the catalog moves. Until the transaction commits, every
            # mind still resolves at the old root.
            from storage_migration import relocate, relocate_finish, relocation_switch
            for scope in relocating:
                relocate(self, scope, target)
            for scope in relocating:
                relocate_finish(self, scope, target)
            if relocating:
                relocation_switch(self, target, info, relocating)
            else:
                self._record_volume(target, info)
            self.mycelium_root = target
            self.volume_error = None
        else:
            with closing(self._catalog_db()) as db, db:
                db.execute("""UPDATE storage_settings SET mycelium_root=NULL, volume_dev=NULL,
                    volume_ino=NULL, updated=? WHERE singleton=1""",
                    (datetime.now(timezone.utc).isoformat(),))
            self.mycelium_root = target
            self.volume_error = None
        return {**plan, "changed": True, "relocated": relocating}

    @reading
    def storage_operation(self):
        """The running, or last, orchestrated storage operation (contract §5.3).

        Read from the catalog so the frontend can poll it across the stretch in
        which the host itself is stopped and no live process answers."""
        import storage_operations
        with closing(self._catalog_db()) as db:
            return storage_operations.status(db)

    @reading
    def preview_adoption(self, path):
        """Preview adopting an existing Mycelium directory; never writes."""
        from storage_adopt import preview
        return preview(self, path)

    @coordinated
    def adopt_mycelium_root(self, path, *, scopes=None, confirm=False):
        """Adopt an existing Mycelium directory in place (never rewrites a store)."""
        from storage_adopt import adopt
        return adopt(self, path, scopes=scopes, confirm=confirm)

    @coordinated
    def launch_cutover(self, target, *, scopes=None, migrate=False, service=None, timeout=None):
        """Start the detached relocation cutover; the host stops and restarts itself.

        `scopes` imply `--migrate`, which the CLI already requires of `--scope`.
        Without an explicit service the unit this process runs under is named, so
        the detached cutover stops and starts the host that owns it; outside
        systemd there is no unit to name and none is passed."""
        from storage_cutover import unit_name
        argv = [sys.executable, "-B", "-m", "storage_cutover",
                "--data-root", str(self.root), "--mycelium-source", str(self.source),
                "--target", str(target), "--detach"]
        if migrate or scopes:
            argv += ["--migrate"]
        for scope in scopes or ():
            argv += ["--scope", str(scope)]
        service = service or unit_name()
        if service:
            argv += ["--service", str(service)]
        if timeout is not None:
            argv += ["--timeout", str(timeout)]
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent))
        result = subprocess.run(argv, capture_output=True, text=True, env=environment, timeout=60)
        if result.returncode != 0:
            raise InputError(result.stderr.strip() or result.stdout.strip()
                             or "The cutover could not be started.")
        return {"started": True, "unit": "cr-mycelium-cutover", "output": result.stdout.strip()}

    # --- backups and restore (contract §7) -----------------------------------

    def backup_root(self):
        """The destination root: the recorded `B`, else `M/backups` (§3.1, §7)."""
        recorded = self.storage_settings().get("backupRoot")
        return checked_path(Path(recorded)) if recorded else self.mycelium_root / "backups"

    def backup_policy(self):
        settings = self.storage_settings()
        interval = settings.get("backupIntervalHours")
        retention = settings.get("backupRetention")
        return {
            "root": settings["backupRoot"] or str(self.mycelium_root / "backups"),
            "intervalHours": BACKUP_INTERVAL_HOURS if interval is None else int(interval),
            "retention": BACKUP_RETENTION if retention is None else int(retention),
            "external": bool(settings.get("backupRoot")),
        }

    @coordinated
    def set_backup_policy(self, *, root=None, interval_hours=None, retention=None):
        """Update the backup policy; a new destination records its volume identity."""
        policy = self.backup_policy()
        if interval_hours is not None:
            if isinstance(interval_hours, bool) or not isinstance(interval_hours, int) \
                    or not 0 <= interval_hours <= 24 * 365:
                raise InputError("Choose a backup interval between 0 and 8760 hours.")
            policy["intervalHours"] = interval_hours
        if retention is not None:
            if isinstance(retention, bool) or not isinstance(retention, int) or not 1 <= retention <= 100:
                raise InputError("Choose a retention between 1 and 100 archives.")
            policy["retention"] = retention
        identity = None
        if root == "" or root == str(self.mycelium_root / "backups"):
            policy.update(root=str(self.mycelium_root / "backups"), external=False)
        elif root is not None:
            if not isinstance(root, str) or not root.strip():
                raise InputError("Enter the folder that will hold the backup archives.")
            expanded = Path(root).expanduser()
            if not expanded.is_absolute():
                raise InputError("Use an absolute path for the backup folder.")
            try:
                destination = checked_path(expanded)
            except ValueError as error:
                raise InputError("Choose a real folder, not a symlink, for backups.") from error
            self._check_root()
            if any(self._overlap(destination, base) for base in (self.root, self.mycelium_root, self.source)):
                raise InputError("Choose a backup folder separate from memory, data and source directories.")
            self._protect(destination)
            info = self._directory_info(destination)
            if destination == Path(policy["root"]) and policy["external"]:
                settings = self.storage_settings()
                if info is None or (info.st_dev, info.st_ino) != (settings["backupDev"], settings["backupIno"]):
                    raise InputError("The recorded backup volume is unavailable.")
            from storage_backup import directory
            directory(self, destination, create=True)
            if info is None:
                info = destination.stat()
            policy["root"] = str(destination)
            policy["external"] = True
            identity = (info.st_dev, info.st_ino)
        elif policy["external"]:
            settings = self.storage_settings()
            identity = (settings.get("backupDev"), settings.get("backupIno"))
        self._write_backup_settings(policy, identity)
        wake = getattr(self._owner, "schedule_wake", None)
        if wake:
            wake.set()
        return self.backup_policy()

    def _write_backup_settings(self, policy, identity):
        """Persist the policy; only an explicitly chosen destination is recorded.

        The default `M/backups` is resolved on read, never stored, so a policy
        that never chose a destination keeps reporting `external: False` and
        never carries a null volume identity (§7)."""
        dev, ino = identity if identity else (None, None)
        root = policy["root"] if policy["external"] else None
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._catalog_db()) as db, db:
            db.execute("""INSERT INTO storage_settings
                (singleton, backup_root, backup_interval_hours, backup_retention,
                 backup_dev, backup_ino, updated)
                VALUES (1,?,?,?,?,?,?)
                ON CONFLICT(singleton) DO UPDATE SET
                    backup_root=excluded.backup_root,
                    backup_interval_hours=excluded.backup_interval_hours,
                    backup_retention=excluded.backup_retention,
                    backup_dev=excluded.backup_dev,
                    backup_ino=excluded.backup_ino,
                    updated=excluded.updated""",
                (root, policy["intervalHours"], policy["retention"], dev, ino, now))

    def _identity_row(self, scope):
        with closing(self._catalog_db()) as db:
            return self._identity(db, scope)

    def backup_index(self, scope=None):
        columns = "mind, path, kind, created, bytes, verified, sha256"
        with closing(self._catalog_db()) as db:
            if scope is None:
                rows = db.execute(f"SELECT {columns} FROM backup_index ORDER BY created").fetchall()
            else:
                rows = db.execute(f"SELECT {columns} FROM backup_index WHERE mind=? ORDER BY created",
                                  (scope,)).fetchall()
        keys = ("mind", "path", "kind", "created", "bytes", "verified", "sha256")
        return [dict(zip(keys, row)) for row in rows]

    def _backup_checkpoint(self, step):
        """Fault injection boundary for isolated backup and recovery tests."""

    @coordinated
    def backup_mind(self, scope, *, kind="manual"):
        from storage_backup import publish, ROUTINE
        if kind not in ROUTINE:
            return publish(self, scope, kind)
        if not isinstance(scope, str) or scope not in self.registered_ids():
            raise InputError("Choose a registered mind.")
        # Status readers take the same barrier. An unfinished attempt visible
        # after reopening therefore has no confirmed publication.
        with closing(self._catalog_db()) as db, db:
            db.execute("INSERT OR REPLACE INTO backup_attempt VALUES (?,?,?,'interrupted')",
                       (scope, kind, datetime.now(timezone.utc).isoformat()))
        try:
            return publish(self, scope, kind)
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            with closing(self._catalog_db()) as db, db:
                db.execute("UPDATE backup_attempt SET state='failed' WHERE mind=?", (scope,))
            raise

    @coordinated
    def prune_backups(self, scope, *, confirm=False):
        from storage_backup import prune
        if confirm is not True:
            raise InputError("Automatic retention is disabled.")
        return prune(self, scope)

    @coordinated
    def backup_all(self, *, kind="scheduled"):
        """Back up every mind; one mind's failure never blocks the others."""
        results = []
        for row in self.storage_minds():
            try:
                results.append(self.backup_mind(row["id"], kind=kind))
            except (InputError, OSError, sqlite3.Error) as error:
                results.append({"mind": row["id"], "path": None, "error": str(error)})
        return results

    @reading
    def backup_status(self):
        """Policy plus per-mind backup state for Settings (contract §5.3, §8.2)."""
        from storage_backup import status
        return status(self)

    @coordinated
    def adopt_backup_destination(self, *, repair=False):
        """Enrol a destination left unowned by an earlier build (MV-2, MV-3)."""
        from storage_backup import adopt
        return adopt(self, repair=repair)

    @coordinated
    def preview_restore(self, scope, archive, *, digest=None):
        from storage_backup import preview
        return preview(self, scope, archive, digest)

    @coordinated
    def restore_backup(self, scope, archive, *, confirm=False, digest=None):
        from storage_restore import restore
        if confirm is not True:
            raise InputError("Production restore is disabled. Confirm an offline rehearsal explicitly.")
        return restore(self, scope, archive, digest)

    # --- versioning: quicksave, checkpoints and autosave ----------------------

    def _versioned_scope(self, scope=None):
        """Resolve the mind a versioning operation targets; None means active."""
        if scope is None:
            active = self.personal_ai()
            if not active:
                raise InputError("Start a mind before saving a version.")
            scope = active["id"]
        elif not isinstance(scope, str) or scope not in self.registered_ids():
            raise InputError("Choose a registered mind.")
        return scope

    def autosave_policy(self):
        """The automatic-snapshot policy; defaults apply until it is set."""
        settings = self.storage_settings()
        enabled = settings.get("autoEnabled")
        interval = settings.get("autoIntervalHours")
        count = settings.get("autoRetentionCount")
        age = settings.get("autoRetentionAgeHours")
        cap = settings.get("autoRetentionBytes")
        return {
            "enabled": bool(enabled) if enabled is not None else False,
            "intervalHours": AUTO_INTERVAL_HOURS if interval is None else int(interval),
            "retentionCount": AUTO_RETENTION_COUNT if count is None else int(count),
            "retentionAgeHours": AUTO_RETENTION_AGE_HOURS if age is None else int(age),
            "retentionBytes": None if cap is None else int(cap),
        }

    @coordinated
    def set_autosave_policy(self, *, enabled=None, interval_hours=None, retention_count=None,
                            retention_age_hours=None, retention_bytes=_UNSET):
        """Update the automatic-snapshot policy; untouched fields keep their value."""
        policy = self.autosave_policy()
        if enabled is not None:
            if not isinstance(enabled, bool):
                raise InputError("Automatic snapshots are either on or off.")
            policy["enabled"] = enabled
        if interval_hours is not None:
            if isinstance(interval_hours, bool) or not isinstance(interval_hours, int) \
                    or not 1 <= interval_hours <= 8760:
                raise InputError("Choose an autosave interval between 1 and 8760 hours.")
            policy["intervalHours"] = interval_hours
        if retention_count is not None:
            if isinstance(retention_count, bool) or not isinstance(retention_count, int) \
                    or not 1 <= retention_count <= 100:
                raise InputError("Choose an autosave retention between 1 and 100 snapshots.")
            policy["retentionCount"] = retention_count
        if retention_age_hours is not None:
            if isinstance(retention_age_hours, bool) or not isinstance(retention_age_hours, int) \
                    or not 1 <= retention_age_hours <= 8760:
                raise InputError("Choose an autosave age limit between 1 and 8760 hours.")
            policy["retentionAgeHours"] = retention_age_hours
        if retention_bytes is not _UNSET:
            if retention_bytes is not None and (isinstance(retention_bytes, bool)
                                               or not isinstance(retention_bytes, int)
                                               or retention_bytes < 1):
                raise InputError("Choose a disk limit of at least one byte, or no limit.")
            policy["retentionBytes"] = retention_bytes
        self._write_autosave_settings(policy)
        wake = getattr(self._owner, "schedule_wake", None)
        if wake:
            wake.set()
        return self.autosave_policy()

    def _write_autosave_settings(self, policy):
        """Persist only the automatic-snapshot columns; the backup policy's own
        `updated` stamp tracks destination edits and stays untouched."""
        with closing(self._catalog_db()) as db, db:
            db.execute("""INSERT INTO storage_settings
                (singleton, auto_enabled, auto_interval_hours, auto_retention_count,
                 auto_retention_age_hours, auto_retention_bytes)
                VALUES (1,?,?,?,?,?)
                ON CONFLICT(singleton) DO UPDATE SET
                    auto_enabled=excluded.auto_enabled,
                    auto_interval_hours=excluded.auto_interval_hours,
                    auto_retention_count=excluded.auto_retention_count,
                    auto_retention_age_hours=excluded.auto_retention_age_hours,
                    auto_retention_bytes=excluded.auto_retention_bytes""",
                (int(policy["enabled"]), policy["intervalHours"], policy["retentionCount"],
                 policy["retentionAgeHours"], policy["retentionBytes"]))

    @coordinated
    def quicksave_mind(self, scope=None):
        """Replace the mind's fixed quicksave slot with a verified snapshot."""
        from storage_backup import QUICKSAVE, publish
        return publish(self, self._versioned_scope(scope), QUICKSAVE, slot=QUICKSAVE_SLOT)

    @coordinated
    def quickload_mind(self, scope=None, *, confirm=False):
        """Restore the active mind's store from its quicksave slot.

        Non-consuming: the archive stays in place and can be loaded again; the
        restore is journal-fenced and never crosses minds."""
        if confirm is not True:
            raise InputError("Confirm the quickload before replacing the store.")
        scope = self._versioned_scope(scope)
        active = self.personal_ai()
        if active is None or active["id"] != scope:
            raise InputError("A quickload restores the active mind's memory store.")
        row = next((row for row in self.backup_index(scope) if row["kind"] == "quicksave"), None)
        if row is None:
            raise InputError("This mind has no quicksave yet.")
        from storage_restore import restore
        return restore(self, scope, row["path"], digest=row["sha256"])

    @reading
    def quicksave_status(self, scope=None):
        """Availability of the mind's quicksave slot for the IDE and Settings."""
        from storage_backup import QUICKSAVE, archive_state
        scope = self._versioned_scope(scope)
        row = next((row for row in self.backup_index(scope) if row["kind"] == QUICKSAVE), None)
        if row is None:
            return {"mind": scope, "exists": False, "path": None, "created": None,
                    "bytes": None, "state": None, "available": False, "reason": None}
        row["state"] = archive_state(self, scope, row)
        row["available"] = row["state"] == "verified"
        return dict(row, exists=True, reason=None if row["available"] else row["state"])

    @coordinated
    def checkpoint_mind(self, scope=None, name=None):
        """Save a named checkpoint into its own fixed slot."""
        from storage_backup import CHECKPOINT, publish
        cleaned = name.strip() if isinstance(name, str) else ""
        if not CHECKPOINT_NAME.fullmatch(cleaned):
            raise InputError("Name the checkpoint with letters, numbers, spaces, "
                             "underscore, dot or hyphen (up to 64 characters).")
        slug = re.sub(r"[^A-Za-z0-9]+", "-", cleaned).strip("-").lower() or "checkpoint"
        return publish(self, self._versioned_scope(scope), CHECKPOINT, slot=f"checkpoint-{slug}.tar.gz")

    @coordinated
    def autosave_all(self):
        """Snapshot every mind and rotate its automatic history; one mind's
        failure never blocks the others."""
        from storage_backup import AUTO, prune_autosaves, publish
        results = []
        for row in self.storage_minds():
            scope = row["id"]
            try:
                results.append(publish(self, scope, AUTO))
                prune_autosaves(self, scope)
            except (InputError, OSError, sqlite3.Error) as error:
                results.append({"mind": scope, "path": None, "error": str(error)})
        return results

    def autosave_schedule(self):
        """The interval the autosave scheduler polls; zero means never due."""
        policy = self.autosave_policy()
        return {"intervalHours": policy["intervalHours"] if policy["enabled"] else 0}

    # --- migration (contract §6) ---------------------------------------------

    def _journal_row(self, scope, operation):
        with closing(self._catalog_db()) as db:
            row = db.execute("""SELECT id, mind, operation, state, detail, created, updated
                FROM storage_journal WHERE mind=? AND operation=?""", (scope, operation)).fetchone()
        if row is None:
            return None
        item = dict(zip(("id", "mind", "operation", "state", "detail", "created", "updated"), row))
        try:
            item["detail"] = json.loads(item["detail"]) if item["detail"] else None
        except ValueError:
            item["detail"] = None
        return item

    def _journal_write(self, scope, operation, state, detail=None):
        """Record one durable step of a journalled operation (contract §6)."""
        with closing(self._catalog_db()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            self._journal_step(db, scope, operation, state, detail)

    @staticmethod
    def _journal_step(db, scope, operation, state, detail):
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(detail, sort_keys=True) if detail is not None else None
        db.execute("""INSERT INTO storage_journal (id, mind, operation, state, detail, created, updated)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET state=excluded.state, detail=excluded.detail,
                updated=excluded.updated""",
                (f"{operation}:{scope}", scope, operation, state, payload, now, now))

    def journal(self, scope=None, operation=None):
        """The journal rows for Settings; newest first (contract §5.2, §5.3)."""
        query = "SELECT id, mind, operation, state, detail, created, updated FROM storage_journal"
        clauses, parameters = [], []
        if scope is not None:
            clauses.append("mind=?")
            parameters.append(scope)
        if operation is not None:
            clauses.append("operation=?")
            parameters.append(operation)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated DESC"
        with closing(self._catalog_db()) as db:
            rows = db.execute(query, parameters).fetchall()
        keys = ("id", "mind", "operation", "state", "detail", "created", "updated")
        result = []
        for row in rows:
            item = dict(zip(keys, row))
            try:
                item["detail"] = json.loads(item["detail"]) if item["detail"] else None
            except ValueError:
                item["detail"] = None
            result.append(item)
        return result

    @reading
    def migration_plan(self, scope):
        from storage_migration import plan
        return plan(self, scope)

    @coordinated
    def migrate_mind(self, scope, *, confirm=False):
        from storage_migration import migrate
        if confirm is not True:
            raise InputError("Confirm the migration before it moves the mind's memory store.")
        return migrate(self, scope)

    @coordinated
    def recover_migration(self, scope, *, action=None):
        """Resume or discard one interrupted migration (audit MA-2, MA-3).

        Resuming finishes a migration whose manifest or switch was already
        published; abandoning is allowed only while the attempt is still
        disposable, and is refused with the missing evidence named otherwise.
        """
        from storage_recovery import recover
        return recover(self, scope, action=action)

    def _migration_checkpoint(self, step):
        """Fault injection boundary for disposable recovery tests."""

    def layout(self, scope):
        row = self._layout_row(scope)
        return row[0] if row else "legacy"

    def store_path(self, scope):
        return checked_database(self._registered_path(scope))

    def _registered_path(self, scope):
        row = self._layout_row(scope)
        if row and row[0] == "manifest":
            return self.mycelium_root / row[1] / "store.sqlite3"
        return self.root / f"{scope}.sqlite3"

    def state_path(self, scope, kind):
        """Installation-owned per-mind state; it stays at the data root (decision D2)."""
        try:
            prefix, suffix = STATE_KINDS[kind]
        except KeyError:
            raise ValueError(f"Unknown per-mind state kind: {kind!r}.") from None
        return checked_database(self.root / f"{prefix}{scope}{suffix}")

    def manifest_path(self, scope):
        row = self._layout_row(scope)
        if row and row[0] == "manifest":
            return self.mycelium_root / row[1] / "manifest.json"
        return None

    def _manifest_present(self, scope):
        path = self.manifest_path(scope)
        return path is not None and path.is_file()

    @staticmethod
    def read_manifest(path):
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("kind") == MANIFEST_KIND else None

    def _write_manifest(self, scope, slug, identity, *, origin=None, staging=None):
        """Write the mind's self-describing manifest (contract §4).

        Written after the store is durable and verified, and before the registry
        switch; it carries no credentials and no transcript text. Returns the
        fingerprint the caller must record in the catalog."""
        self.require_volume()
        if not re.fullmatch("[a-z0-9-]+", slug):
            raise InputError("Invalid Mycelium directory name.")
        directory = staging or self.mycelium_root / slug
        path = checked_database(directory / "store.sqlite3")
        if not path.is_file() or not self._valid_store(path):
            raise InputError("The mind's memory store is not ready for a manifest.")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise InputError("The mind's memory store failed its integrity check.")
        existing = self.read_manifest(directory / "manifest.json") or {}
        now = datetime.now(timezone.utc).isoformat()
        info = path.stat()
        manifest = {
            "kind": MANIFEST_KIND,
            "version": MANIFEST_VERSION,
            "id": scope,
            "identity": {"id": identity.get("id") or "", "name": identity.get("name") or ""},
            "created": existing.get("created") or now,
            "updated": now,
            "store": {"engine": "sqlite", "path": "store.sqlite3", "format": STORE_FORMAT,
                      "bytes": info.st_size, "integrity": file_digest(path),
                      "integrityScope": "main-file-at-manifest-publication"},
            "origin": origin or existing.get("origin")
                      or {"kind": "native", "source": None, "migratedAt": None},
            "volume": {"dev": self.mycelium_root.stat().st_dev},
        }
        payload = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=directory,
                                         prefix=".manifest-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / "manifest.json")
        self._fsync_directory(directory)
        return sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def discover_limits():
        """The explicit preview limits, so callers can show what was skipped (S1)."""
        return {"candidates": DISCOVER_CANDIDATE_LIMIT, "bytes": DISCOVER_BYTE_LIMIT}

    def discover_minds(self, path=None):
        """Preview immediate candidates only. Never register, activate or repair."""
        return self.discover_report(path)["candidates"]

    @reading
    def discover_report(self, path=None, *, verify=False):
        """Preview immediate candidates, bounded and optionally verified.

        A capped `quick_check` (bounded candidate count and total bytes) runs by
        default; `verify=True` adds the deeper, unbounded `integrity_check` as an
        explicit step. Never registers, activates or repairs. `incomplete`
        reports when a limit stopped the scan early, with the limits named (S1).
        """
        limits = self.discover_limits()
        root = self.mycelium_root
        if path is not None:
            if not isinstance(path, str) or not Path(path).expanduser().is_absolute():
                raise InputError("Choose an absolute Mycelium directory.")
            root = checked_path(Path(path).expanduser())
            if not root.is_dir() or root == root.parent:
                raise InputError("Choose an existing application folder, not a disk root.")
        if not root.is_dir() or root.resolve() != root:
            return {"candidates": [], "incomplete": False, "verify": verify, "limits": limits}
        stored = self._stored_mycelium_root()
        if stored and root == self.mycelium_root and (stored[0] != root or authority.identity(root) != stored[1:]):
            return {"candidates": [], "incomplete": False, "verify": verify, "limits": limits}
        with closing(self._catalog_db()) as db:
            known = dict(db.execute("SELECT id,slug FROM mycelia"))
            identities = {row[0] for row in db.execute("SELECT id FROM identities")}
        found = []
        examined = 0
        incomplete = False
        for directory in sorted(root.iterdir()):
            if len(found) >= limits["candidates"]:
                incomplete = True
                break
            if directory.is_symlink():
                continue
            if directory.is_file() and re.fullmatch(r"[a-f0-9]{32}\.sqlite3", directory.name):
                try:
                    size = directory.stat().st_size
                except OSError:
                    size = 0
                if examined + size > limits["bytes"]:
                    incomplete = True
                    break
                examined += size
                if root != self.root or directory.stem not in known:
                    found.append(dict(path=str(directory), status="unbound legacy file", available=False))
                continue
            if not directory.is_dir() or directory.resolve() != directory:
                continue
            manifest = directory / "manifest.json"
            path = directory / "store.sqlite3"
            if not manifest.exists() and not path.exists():
                continue
            item = {"path": str(directory), "available": False}
            try:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                if examined + size > limits["bytes"]:
                    incomplete = True
                    break
                examined += size
                if checked_database(manifest).stat().st_size > 65536:
                    raise InputError("Oversized manifest.")
                data = self._parse_manifest(manifest.read_bytes())
                if root == self.mycelium_root and known.get(data["id"]) == directory.name:
                    continue
                item.update(id=data["id"], identity={k: data["identity"][k] for k in ("id", "name")},
                            status="unverified")
                # Never open a foreign WAL or run the mutable Store constructor.
                with self.open_snapshot(path, self.fingerprint(path)) as store:
                    self.validate_snapshot(store, {self.base_reader, self.cell_reader})
                    if (store.db.execute("PRAGMA application_id").fetchone()[0] or
                            store.db.execute("PRAGMA user_version").fetchone()[0]):
                        raise InputError("Unsupported or damaged SQLite store.")
                    if verify and store.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise InputError("Unsupported or damaged SQLite store.")
                if data["id"] in known or data["identity"]["id"] in identities:
                    item["status"] = "conflict"
            except (OSError, ValueError, sqlite3.Error, RecursionError) as error:
                item.update(status="invalid", error=str(error))
            found.append(item)
        for item in found:
            if "id" in item and any(other is not item and "id" in other and
                    (other["id"] == item["id"] or other["identity"]["id"] == item["identity"]["id"])
                    for other in found):
                item["status"] = "conflict"
        return {"candidates": found, "incomplete": incomplete, "verify": verify, "limits": limits}

    def _new_store(self, db, scope, name):
        """Reserve a store location for a new mind under the current root policy."""
        self.require_volume()
        if db.execute("SELECT 1 FROM storage_journal WHERE state!='done'").fetchone():
            raise InputError("Recover incomplete storage operations before creating a mind.")
        if self.mycelium_root == self.root:
            return "legacy", None, checked_database(self.root / f"{scope}.sqlite3")
        for registered, in db.execute("SELECT id FROM mycelia WHERE layout='manifest'"):
            self.require_volume(registered)
        slug = self._allocate_slug(db, name)
        return "manifest", slug, checked_database(self.mycelium_root / slug / "store.sqlite3")

    def _allocate_slug(self, db, name):
        """A stable, collision-suffixed directory name for a mind (§3.2)."""
        base = mind_slug(name)
        slug, number = base, 2
        while (db.execute("SELECT 1 FROM mycelia WHERE slug=?", (slug,)).fetchone()
               or (self.mycelium_root / slug).exists()):
            slug = f"{base}-{number}"
            number += 1
        return slug

    @staticmethod
    def _fsync_directory(directory):
        if _WINDOWS:
            return
        handle = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)

    def _write_marker(self, marker, path):
        """Record the pending store's exact location so a crash cannot orphan it."""
        with marker.open("xb") as pending:
            pending.write(os.fsencode(path))
            pending.flush()
            os.fsync(pending.fileno())
        self._fsync_directory(self.root)
        if path.parent != self.root:
            self._fsync_directory(path.parent)

    def list(self):
        with closing(self._catalog_db()) as db:
            personal = [
                {"id": instance_id, "name": name, "readOnly": False, "kind": "personal",
                 "identity": {"id": identity_id, "name": identity_name} if identity_id else None}
                for instance_id, name, identity_id, identity_name in db.execute(
                    """SELECT mycelia.id, mycelia.name, identities.id, identities.name
                    FROM mycelia LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                    LEFT JOIN identities ON identities.id=identity_bindings.identity"""
                )
            ]
        attached = [
            {"id": snapshot_id, "name": name, "readOnly": True, "kind": "native-snapshot", "identity": None}
            for snapshot_id, (name, _, _) in self.attachments.items()
        ]
        return sorted(personal + attached, key=lambda item: name_key(item["name"]))

    def create(self, name):
        if self.mycelium_root != self.root:
            return self.add_mind(name)
        return self.create_scope(name, personal_ai=False)

    def start_personal_ai(self, name, *, source_id=None):
        if source_id is not None and (not isinstance(source_id, str) or not ID.fullmatch(source_id)):
            raise InputError("Choose a valid saved memory store.")
        return self.create_scope(name, personal_ai=True, source_id=source_id)

    @staticmethod
    def _personal_ai(db):
        return db.execute("""SELECT personal_ai.scope, identities.id, identities.name, personal_ai.source_scope
            FROM personal_ai JOIN identity_bindings ON identity_bindings.scope=personal_ai.scope
            JOIN identities ON identities.id=identity_bindings.identity WHERE singleton=1""").fetchone()

    @staticmethod
    def _scope_row(scope, name, identity):
        return {"id": scope, "name": name, "readOnly": False, "kind": "personal", "identity": identity}

    def personal_ai(self):
        with closing(self._catalog_db()) as db:
            result = self._personal_ai(db)
            if not result:
                return None
            scope, identity_id, name, _ = result
            return self._scope_row(scope, name, {"id": identity_id, "name": name})

    @coordinated
    def rename_personal_ai(self, name):
        """Rename the active mind in place.

        Only the bound identity's display name changes: the memory store, the
        scope id and the identity id are all preserved, so the mind's Mycelium
        and history are untouched."""
        name = clean_name(name)
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = self._personal_ai(db)
            if active is None:
                raise InputError("Start a mind before renaming it.")
            scope, identity_id, _, _ = active
            self.require_volume(scope)
            db.execute("""UPDATE identities SET name=? WHERE id=(
                SELECT identity FROM identity_bindings JOIN personal_ai
                ON personal_ai.scope=identity_bindings.scope WHERE personal_ai.singleton=1)""", (name,))
            row = db.execute("SELECT layout, slug FROM mycelia WHERE id=?", (scope,)).fetchone()
            if row and row[0] == "manifest" and row[1] and self.store_path(scope).is_file():
                # A rename is display-only; the directory is not renamed, but the
                # manifest's identity snapshot is refreshed opportunistically.
                fingerprint = self._write_manifest(scope, row[1], {"id": identity_id, "name": name})
                db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, scope))
        return self._scope_row(scope, name, {"id": identity_id, "name": name})

    @reading
    def legacy_candidates(self):
        with closing(self._catalog_db()) as db:
            if self._personal_ai(db) is not None:
                return []
            rows = db.execute("SELECT id, name FROM mycelia ORDER BY normalized_name").fetchall()
        candidates = []
        for scope, name in rows:
            identity = self._identity_row(scope)
            item = dict(id=scope, name=identity["name"] if identity else name, identity=identity,
                        path=str(self._registered_path(scope)), available=False)
            try:
                self.require_volume(scope)
                if not self._valid_store(self.store_path(scope)):
                    raise InputError("Incompatible or damaged memory store.")
                item["available"] = True
            except (ValueError, OSError, sqlite3.Error) as error:
                item["error"] = str(error)
            candidates.append(item)
        return candidates

    def clear_setup(self, marker, instance_id, *, registered):
        # A path named in an interrupted marker is not proof of ownership.
        # Preserve incomplete setup artifacts for explicit recovery.
        if registered and marker == self.root / f".setup-{instance_id}":
            checked_database(marker).unlink(missing_ok=True)

    @coordinated
    def create_scope(self, name, *, personal_ai, source_id=None):
        name = clean_name(name)
        normalized_name = name_key(name)
        instance_id = source_id if source_id is not None else uuid4().hex
        identity = {"id": uuid4().hex, "name": name} if personal_ai else None
        marker = self.root / f".setup-{instance_id}"
        marked = registered = False
        layout = slug = None
        try:
            with closing(self._catalog_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                existing = self._personal_ai(db)
                if personal_ai and existing:
                    scope, identity_id, current_name, old_source = existing
                    if current_name == name and old_source == source_id:
                        return self._scope_row(scope, name, {"id": identity_id, "name": name})
                    raise InputError("This installation already has a personal AI.")
                if personal_ai and db.execute("SELECT 1 FROM personal_ai").fetchone():
                    raise InputError("The active identity binding is incomplete. Recover the catalog first.")
                if source_id is None:
                    if personal_ai and (any(self.root.glob(".setup-*")) or any(
                            item["kind"] != "unregistered" for item in self.scan_anomalies())):
                        raise InputError("Incomplete installation. Recover the original stores before starting empty.")
                    if any(name_key(attached_name) == normalized_name for attached_name, _, _ in self.attachments.values()):
                        raise InputError("That mind name is already in use.")
                    # An archived store label must not reserve the new mind's display name.
                    store_name = name
                    if personal_ai and db.execute("SELECT 1 FROM mycelia WHERE normalized_name=?", (normalized_name,)).fetchone():
                        store_name = f"{name} ({instance_id})"
                    layout, slug, path = self._new_store(db, instance_id, store_name)
                    if path.exists():
                        raise InputError("Could not allocate a new memory store. Try again.")
                    if layout == "manifest":
                        (self.mycelium_root / slug).mkdir(mode=0o700)
                    db.execute("""INSERT INTO mycelia (id, name, normalized_name, layout, slug)
                        VALUES (?,?,?,?,?)""",
                        (instance_id, store_name, name_key(store_name), layout, slug))
                    self._write_marker(marker, path)
                    marked = True
                    with closing(self.store_type(path)) as store:
                        self.retrieval.setup(store)
                else:
                    if not db.execute("SELECT 1 FROM mycelia WHERE id=?", (source_id,)).fetchone():
                        raise KeyError(source_id)
                    self.require_volume(source_id)
                    if not self._valid_store(self.store_path(source_id)):
                        raise InputError("The selected memory store is missing, incompatible or damaged.")
                if identity is not None:
                    legacy = self._identity(db, instance_id)
                    if legacy:
                        if legacy["name"] != name:
                            raise InputError("Use the registered identity name for this mind.")
                        identity = legacy
                    else:
                        db.execute("INSERT INTO identities VALUES (?,?)", (identity["id"], identity["name"]))
                        db.execute("""INSERT INTO identity_bindings VALUES (?,?) ON CONFLICT(scope)
                            DO UPDATE SET identity=excluded.identity""", (instance_id, identity["id"]))
                    db.execute("INSERT INTO personal_ai VALUES (1,?,?)", (instance_id, source_id))
                if slug:
                    bound = db.execute("""SELECT identities.id, identities.name FROM identity_bindings
                        JOIN identities ON identities.id=identity_bindings.identity WHERE scope=?""",
                        (instance_id,)).fetchone()
                    snapshot = {"id": bound[0], "name": bound[1]} if bound else {"id": "", "name": name}
                    fingerprint = self._write_manifest(instance_id, slug, snapshot)
                    db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, instance_id))
                self._pin(db, instance_id)
            registered = True
        except sqlite3.IntegrityError as error:
            raise InputError("That mind name is already in use.") from error
        finally:
            if marked:
                self.clear_setup(marker, instance_id, registered=registered)
        return self._scope_row(instance_id, name, identity)

    @reading
    def minds(self):
        """List registered minds that have a usable memory store."""
        with closing(self._catalog_db()) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    identities.id, identities.name
                FROM mycelia JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                JOIN identities ON identities.id=identity_bindings.identity
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
        active = self.personal_ai()
        active_id = active["id"] if active else None
        result = []
        for scope, _store_name, stored_layout, slug, identity_id, identity_name in rows:
            try:
                self.require_volume(scope)
                path = self.store_path(scope)
            except (OSError, ValueError):
                continue
            if not path.is_file():
                continue
            memory_count = 0
            generated_count = 0
            conversation_count = 0
            created_at = None
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as store:
                    memory_count, earliest, generated, conversation = store.execute("""
                        SELECT COUNT(DISTINCT cluster), MIN(added_time),
                               COUNT(DISTINCT CASE WHEN source='memory-processing'
                                       OR source LIKE 'memory-processing/%' THEN cluster END),
                               COUNT(DISTINCT CASE WHEN source='conversation'
                                       OR source LIKE 'conversation/%' THEN cluster END)
                        FROM memories
                    """).fetchone()
                    memory_count = int(memory_count or 0)
                    generated_count = int(generated or 0)
                    conversation_count = int(conversation or 0)
                    created_at = earliest
            except sqlite3.Error:
                pass
            if created_at is None:
                info = path.stat()
                born = getattr(info, "st_birthtime", None) or info.st_ctime
                created_at = datetime.fromtimestamp(born, timezone.utc).isoformat()
            result.append({
                **self._scope_row(scope, identity_name, {"id": identity_id, "name": identity_name}),
                "active": scope == active_id,
                "layout": self.layout(scope),
                "slug": slug,
                "path": str(path),
                "memoryCount": memory_count,
                "memoryBreakdown": {
                    "generated": generated_count,
                    "conversation": conversation_count,
                    "other": max(0, memory_count - generated_count - conversation_count),
                },
                "createdAt": created_at,
            })
        return result

    @coordinated
    def add_mind(self, name):
        """Create a fresh identity-bound mind without changing the active one."""
        name = clean_name(name)
        normalized_name = name_key(name)
        instance_id = uuid4().hex
        marker = self.root / f".setup-{instance_id}"
        marked = registered = False
        layout = slug = None
        try:
            with closing(self._catalog_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM mycelia WHERE normalized_name=?", (normalized_name,)).fetchone():
                    raise InputError("That mind name is already in use.")
                if any(name_key(attached_name) == normalized_name
                       for attached_name, _, _ in self.attachments.values()):
                    raise InputError("That mind name is already in use.")
                layout, slug, path = self._new_store(db, instance_id, name)
                if path.exists():
                    raise InputError("Could not allocate a new memory store. Try again.")
                if layout == "manifest":
                    (self.mycelium_root / slug).mkdir(mode=0o700)
                db.execute("""INSERT INTO mycelia (id, name, normalized_name, layout, slug)
                    VALUES (?,?,?,?,?)""", (instance_id, name, normalized_name, layout, slug))
                self._write_marker(marker, path)
                marked = True
                with closing(self.store_type(path)) as store:
                    self.retrieval.setup(store)
                identity_id = uuid4().hex
                db.execute("INSERT INTO identities VALUES (?,?)", (identity_id, name))
                db.execute("INSERT INTO identity_bindings VALUES (?,?)", (instance_id, identity_id))
                if slug:
                    fingerprint = self._write_manifest(instance_id, slug, {"id": identity_id, "name": name})
                    db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, instance_id))
                self._pin(db, instance_id)
            registered = True
        except sqlite3.IntegrityError as error:
            raise InputError("That mind name is already in use.") from error
        finally:
            if marked:
                self.clear_setup(marker, instance_id, registered=registered)
        return self._scope_row(instance_id, name, {"id": identity_id, "name": name})

    @coordinated
    def switch_mind(self, scope):
        """Point the single active-mind binding at another registered mind."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a mind.")
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT identities.id, identities.name
                FROM mycelia JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                JOIN identities ON identities.id=identity_bindings.identity
                WHERE mycelia.id=?""", (scope,)).fetchone()
            if row is None:
                raise KeyError(scope)
            self.require_volume(scope)
            if not self._valid_store(self.store_path(scope)):
                raise InputError("That mind’s memory store is missing or incompatible.")
            active = self._personal_ai(db)
            if active is None:
                raise InputError("Start a mind before switching.")
            if active[0] != scope:
                db.execute("UPDATE personal_ai SET scope=? WHERE singleton=1", (scope,))
        return self._scope_row(scope, row[1], {"id": row[0], "name": row[1]})

    def _valid_store(self, path):
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                self.validate_snapshot(SimpleNamespace(db=db), {self.base_reader, self.cell_reader})
                return (not db.execute("PRAGMA user_version").fetchone()[0]
                        and not db.execute("PRAGMA application_id").fetchone()[0]
                        and db.execute("PRAGMA quick_check").fetchone()[0] == "ok")
        except (sqlite3.Error, ValueError):
            return False

    @reading
    def scan_anomalies(self):
        """Report unregistered, missing, invalid, orphaned or unavailable stores.

        A pending storage operation is reported under its own `migration` kind,
        not mislabelled `volume` (MA-3). A manifest directory copied under `M`,
        or an unregistered manifest directory, is reported too (A3); nothing
        here deletes or adopts one."""
        with closing(self._catalog_db()) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    mycelia.manifest_fingerprint,
                    CASE WHEN identity_bindings.scope IS NULL THEN 0 ELSE 1 END
                FROM mycelia LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_journal'").fetchone():
                pending = {scope for scope, in db.execute(
                    "SELECT DISTINCT mind FROM storage_journal WHERE state!='done'")}
            else:
                pending = set()
        known = {row[0] for row in rows}
        registered_manifests = {self.mycelium_root / row[3]: row[0]
                                for row in rows if row[2] == "manifest" and row[3]}
        anomalies = []
        for scope, name, layout, slug, fingerprint, bound in rows:
            path = self._registered_path(scope)
            try:
                self.require_volume(scope)
                exists = path.is_file()
            except (OSError, ValueError) as error:
                anomalies.append({"id": scope, "name": name,
                                  "kind": "migration" if scope in pending else "volume",
                                  "hasStore": False, "bytes": 0, "error": str(error)})
                continue
            if not bound and exists and self._valid_store(path):
                anomalies.append({"id": scope, "name": name, "kind": "unregistered",
                                  "hasStore": exists, "bytes": path.stat().st_size if exists else 0})
            elif not exists or not self._valid_store(path):
                anomalies.append({"id": scope, "name": name,
                                  "kind": "missing" if not exists else "invalid",
                                  "hasStore": exists, "bytes": path.stat().st_size if exists else 0})
        seen = set()
        directories = [self.root]
        # Orphan and manifest-directory reporting is a bounded read-only preview
        # on the recorded volume. A foreign claim still forbids all registration
        # and writes.
        stored = self._stored_mycelium_root()
        if (self.mycelium_root != self.root and self.mycelium_root.is_dir()
                and self.mycelium_root.resolve() == self.mycelium_root
                and (stored is None or (self.mycelium_root == stored[0]
                                        and authority.identity(self.mycelium_root) == stored[1:]))):
            directories.append(self.mycelium_root)
        for directory in directories:
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir()):
                match = re.fullmatch(r"([a-f0-9]{32})\.sqlite3", path.name)
                if match and match[1] not in known and not path.is_symlink() and path.is_file() and path not in seen:
                    seen.add(path)
                    anomalies.append({"id": match[1], "name": "", "kind": "orphan", "path": str(path),
                                      "hasStore": True, "bytes": path.stat().st_size})
                    continue
                if not path.is_dir() or path.is_symlink() or path.resolve() != path:
                    continue
                manifest = path / "manifest.json"
                if not manifest.is_file():
                    continue
                data = self.read_manifest(manifest)
                store = path / "store.sqlite3"
                exists = store.is_file()
                bytes_ = store.stat().st_size if exists else 0
                expected = registered_manifests.get(path)
                manifest_id = data.get("id") if isinstance(data, dict) and isinstance(data.get("id"), str) else ""
                if expected is not None and manifest_id == expected:
                    continue
                name = path.name
                if isinstance(data, dict):
                    name = (data.get("identity") or {}).get("name") or name
                if manifest_id in known:
                    # A duplicate copy of a registered mind: report it without
                    # shadowing the registered store's availability.
                    manifest_id = ""
                anomalies.append({
                    "id": manifest_id, "name": name, "kind": "manifest", "path": str(path),
                    "hasStore": exists, "bytes": bytes_,
                    "error": "Manifest directory is not registered in the catalog.",
                })
        return anomalies

    @coordinated
    def restore_mind(self, scope, name):
        """Register a leftover store as a mind without changing the active one."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a memory store to restore.")
        name = clean_name(name)
        normalized_name = name_key(name)
        self.require_volume(scope)
        if any(name_key(label) == normalized_name for label, _, _ in self.attachments.values()):
            raise InputError("That mind name is already in use.")
        if self.layout(scope) != "legacy":
            raise InputError("Manifest recovery requires explicit attachment.")
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM identity_bindings WHERE scope=?", (scope,)).fetchone():
                raise InputError("That memory store is already a registered mind.")
            if not self._valid_store(self.store_path(scope)):
                raise InputError("The original memory store must be available.")
            if db.execute("SELECT 1 FROM mycelia WHERE normalized_name=? AND id<>?", (normalized_name, scope)).fetchone():
                raise InputError("That mind name is already in use.")
            identity_id = uuid4().hex
            db.execute("UPDATE mycelia SET name=?,normalized_name=? WHERE id=?", (name,normalized_name,scope))
            db.execute("INSERT INTO identities VALUES (?,?)", (identity_id, name))
            db.execute("INSERT INTO identity_bindings VALUES (?,?)", (scope, identity_id))
            self._pin(db, scope)
        return self._scope_row(scope, name, {"id": identity_id, "name": name})

    @coordinated
    def delete_anomaly(self, scope, path=None):
        """Deliberately delete one leftover or broken memory store.

        The active mind is protected: it is never removed here. Every other
        leftover is cleared on the operator's own request — its store file, its
        per-mind state files, its setup marker and, for a manifest layout, its
        Mycelium directory. The exact paths removed are returned so the caller
        can show what was deleted; nothing is removed silently. The files'
        volume must be reachable and no incomplete storage operation may be
        pending, or the store is left untouched.

        A manifest directory the catalog does not own (an unregistered copy the
        scanner reported) has no id to resolve, so the caller passes its exact
        `path`; removal stays bounded to a direct child of the Mycelium root."""
        if path is not None:
            self.require_volume()
            return {"id": scope, "deleted": self._remove_mind_directory(Path(path))}
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a memory store to delete.")
        active = self.personal_ai()
        if active is not None and active["id"] == scope:
            raise InputError("The active mind is protected and cannot be deleted.")
        self.require_volume()
        with closing(self._catalog_db()) as db:
            if db.execute("SELECT 1 FROM storage_journal WHERE mind=? AND state!='done'",
                          (scope,)).fetchone():
                raise InputError("An incomplete storage operation requires recovery before deletion.")
        row = self._layout_row(scope)
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            bound = db.execute("SELECT identity FROM identity_bindings WHERE scope=?", (scope,)).fetchone()
            db.execute("DELETE FROM identity_bindings WHERE scope=?", (scope,))
            if bound:
                db.execute("DELETE FROM identities WHERE id=? AND NOT EXISTS "
                           "(SELECT 1 FROM identity_bindings WHERE identity=?)", (bound[0], bound[0]))
            db.execute("UPDATE personal_ai SET source_scope=NULL WHERE source_scope=?", (scope,))
            db.execute("DELETE FROM store_bindings WHERE scope=?", (scope,))
            db.execute("DELETE FROM mycelia WHERE id=?", (scope,))
        removed = []
        for base in self._cleanup_paths(scope, row):
            for suffix in ("", "-journal", "-wal", "-shm"):
                target = Path(f"{base}{suffix}")
                if target.is_symlink() or target.is_file():
                    target.unlink()
                    removed.append(str(target))
        marker = self.root / f".setup-{scope}"
        if marker.is_symlink() or marker.is_file():
            marker.unlink()
            removed.append(str(marker))
        if row is not None and row[0] == "manifest":
            removed.extend(self._remove_mind_directory(self.mycelium_root / row[1]))
        return {"id": scope, "deleted": removed}

    def _cleanup_paths(self, scope, row):
        """Raw store and state paths to unlink for a scope, before canonical checks.

        Deletion must remove the exact file the anomaly scanner reported, so this
        resolution tolerates a leftover or a symlinked file; every path a reader
        or writer receives still goes through `checked_database`."""
        if row is not None and row[0] == "manifest":
            store = self.mycelium_root / row[1] / "store.sqlite3"
        else:
            store = self.root / f"{scope}.sqlite3"
            if row is None and self.mycelium_root != self.root:
                leftover = self.mycelium_root / f"{scope}.sqlite3"
                if leftover.is_symlink() or leftover.is_file():
                    store = leftover
        return [store, *(self.root / f"{prefix}{scope}{suffix}"
                         for prefix, suffix in STATE_KINDS.values())]

    def _remove_mind_directory(self, directory):
        """Remove a mind directory this installation created inside the Mycelium root."""
        if directory.parent != self.mycelium_root or directory == self.root or not directory.is_dir():
            return []
        removed = []
        for name in ("manifest.json", ".manifest.json.partial", "store.sqlite3",
                     "store.sqlite3-journal", "store.sqlite3-wal", "store.sqlite3-shm"):
            target = directory / name
            if target.is_symlink() or target.is_file():
                target.unlink()
                removed.append(str(target))
        try:
            directory.rmdir()
        except OSError:
            pass
        else:
            removed.append(str(directory))
        return removed

    @reading
    def validate_recall_ids(self, instance_id, ids):
        self.require_personal(instance_id)
        if not isinstance(ids, (list, tuple)) or len(ids) > RECENT_LIMIT or not all(
            isinstance(item, str) and ID.fullmatch(item) for item in ids
        ):
            raise InputError("Invalid recalled memory IDs.")
        if not ids:
            return
        self.require_volume(instance_id)
        path = self.store_path(instance_id)
        placeholders = ",".join("?" for _ in ids)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            found = {row[0] for row in db.execute(
                f"SELECT id FROM memories WHERE id=cluster AND id IN ({placeholders})", ids
            )}
        if set(ids) != found:
            raise InputError("The recalled memory is outside the selected mind.")

    @staticmethod
    def _identity(db, scope):
        row = db.execute("""SELECT identities.id, identities.name FROM identity_bindings
            JOIN identities ON identities.id=identity_bindings.identity WHERE scope=?""", (scope,)).fetchone()
        return {"id": row[0], "name": row[1]} if row else None

    def identity(self, scope):
        self.require_personal(scope)
        with closing(self._catalog_db()) as db:
            return self._identity(db, scope)

    @contextmanager
    def identity_guard(self, scope):
        """Keep the binding stable while accepting a turn into its scoped database."""
        with self.operation(exclusive=False):
            self.require_personal(scope)
            self.require_volume(scope)
            with closing(self._catalog_db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                yield self._identity(db, scope)

    def require_personal(self, instance_id):
        if instance_id in self.attachments:
            raise ReadOnlyError("This attached memory store is read-only.")
        if ID.fullmatch(instance_id) is None:
            raise KeyError(instance_id)
        with closing(self._catalog_db()) as db:
            if not db.execute("""SELECT 1 FROM mycelia m JOIN personal_ai p ON p.scope=m.id
                                 WHERE p.singleton=1 AND m.id=?""", (instance_id,)).fetchone():
                raise KeyError(instance_id)

    @contextmanager
    def open(self, instance_id):
        if instance_id in self.attachments:
            _, path, fingerprint = self.attachments[instance_id]
            with self.open_snapshot(path, fingerprint) as store:
                yield store
            return
        with self.operation(exclusive=False):
            self.require_personal(instance_id)
            self.require_volume(instance_id)
            path = self.store_path(instance_id)
            # Store.__init__ would silently initialize a missing database.
            # Bind the native methods to an existing-only connection instead.
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
                self.require_volume(instance_id)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                if db.execute("PRAGMA user_version").fetchone()[0] or db.execute("PRAGMA application_id").fetchone()[0]:
                    raise InputError("Unsupported Mycelium schema. Reopen with a compatible version.")
                db.execute("SELECT id, cluster, source FROM memories LIMIT 0")
                db.execute("SELECT src,dst,relation FROM links LIMIT 0")
                store = self.store_type.__new__(self.store_type)
                store.db = db
                yield store

    def chunks(self, text):
        chunk = []
        size = 0
        for char in text:
            width = len(char.encode("utf-8"))
            if size + width > self.cell_bytes:
                yield "".join(chunk)
                chunk = []
                size = 0
            chunk.append(char)
            size += width
        yield "".join(chunk)

    def capture(self, instance_id, value, *, operation_id=None, source="control-room", provenance=None):
        if instance_id in self.attachments:
            self.require_personal(instance_id)
        text = clean_text(value, label="Memory", max_bytes=MAX_TEXT_BYTES, strip=False)
        source = clean_text(source, label="Source", max_bytes=512)
        if provenance is not None and (not isinstance(provenance, dict) or provenance.get("scopeId") != instance_id):
            raise InputError("This memory was saved in a different mind.")
        snapshot = (json.dumps(provenance, sort_keys=True, allow_nan=False)
                    if provenance is not None else None)
        if operation_id is None:
            entry_id = uuid4().hex
        else:
            operation_id = clean_text(operation_id, label="Operation ID", max_bytes=512)
            entry_id = sha256(f"control-room-capture:{operation_id}".encode()).hexdigest()[:32]
        created_at = datetime.now(timezone.utc).isoformat()
        region = None
        if isinstance(provenance, dict):
            conversation = provenance.get("conversationId")
            if isinstance(conversation, str) and conversation:
                region = "chat:" + conversation
        if region is None:
            prefix = source.split("/", 1)[0]
            region = "source:" + prefix if prefix else None
        with self.open(instance_id) as store:
            db = store.db
            with db:
                db.execute("BEGIN IMMEDIATE")
                if snapshot is not None:
                    db.execute(PROVENANCE_SCHEMA)
                if operation_id is not None and db.execute(
                    "SELECT 1 FROM memories WHERE id = ?", (entry_id,)
                ).fetchone():
                    first = store.recall(entry_id)
                    existing = self.entry(store, first)
                    if existing["text"] != text or first["source"] != source:
                        raise InputError("This capture operation already used different content.")
                    stored = self.provenance(store, [entry_id]).get(entry_id)
                    if stored != provenance:
                        raise InputError("This capture operation already used different provenance.")
                    return existing
                store.db = CaptureTransaction(db)
                try:
                    if len(text.encode("utf-8")) <= self.cell_max_bytes and hasattr(store, "teach_cell"):
                        # One logical memory is one sealed cell; no fragment rows.
                        store.teach_cell(entry_id, text, entry_id, None, source, added_time=created_at)
                    else:
                        for i, chunk in enumerate(self.chunks(text)):
                            cell_id = entry_id if i == 0 else f"{entry_id}-{i:04d}"
                            store.teach(cell_id, chunk, entry_id, None, source, added_time=created_at)
                    self.retrieval.describe(store, entry_id, [text], region=region)
                finally:
                    store.db = db
                if snapshot is not None:
                    db.execute("INSERT INTO memory_provenance VALUES (?,?)", (entry_id, snapshot))
        return {"id": entry_id, "text": text, "createdAt": created_at}

    def entry(self, store, first):
        parts = [first["text"]]
        for row in store.db.execute(
            "SELECT id FROM memories WHERE cluster = ? AND id != ? ORDER BY id",
            (first["id"], first["id"]),
        ):
            parts.append(store.recall(row["id"])["text"])
        return {"id": first["id"], "text": "".join(parts), "createdAt": first["added_time"]}

    def memories(self, instance_id, query="", *, limit=RECENT_LIMIT, attribution=None):
        attached = instance_id in self.attachments
        event_request_id = uuid4().hex
        telemetry = None
        with self.open(instance_id) as store:
            with store.db:
                store.db.execute("BEGIN")
                if query.strip():
                    if attached and not store.db.execute(
                        "SELECT 1 FROM pragma_table_list WHERE name='descriptors' AND type='table'"
                    ).fetchone():
                        return []
                    find_result = self.retrieval.find(store, query, limit=limit, links=True)
                    first_cells = find_result["memories"]
                    telemetry = find_result
                elif attached:
                    ids = store.db.execute(
                        """SELECT id FROM memories ORDER BY
                        event_time IS NULL, event_time DESC, added_time DESC, id LIMIT ?""",
                        (limit,),
                    )
                    first_cells = [store.recall(row["id"]) for row in ids]
                else:
                    ids = store.db.execute(
                        "SELECT id FROM memories WHERE id = cluster ORDER BY added_time DESC, id LIMIT ?",
                        (limit,),
                    )
                    first_cells = [store.recall(row["id"]) for row in ids]

                def _journal_returned(entries):
                    access_ids = []
                    for entry in entries:
                        access_id = self._record_access(
                            instance_id, entry["id"], "recall", attribution)
                        access_ids.append(access_id)
                        self._record_outbound(
                            instance_id, access_id, event_request_id,
                            "reader-returned", "returned", attribution=attribution)
                    if telemetry is not None:
                        self._record_lookup(
                            instance_id, event_request_id, access_ids=access_ids,
                            telemetry=telemetry, attribution=attribution)
                    return access_ids

                if attached:
                    entries = [self.snapshot_entry(cell) for cell in first_cells]
                    _journal_returned(entries)
                    return entries
                entries = [self.entry(store, cell) for cell in first_cells]
                provenance = self.provenance(store, [entry["id"] for entry in entries])
                for entry in entries:
                    snapshot = provenance.get(entry["id"])
                    if snapshot is not None:
                        entry["provenance"] = {key: value for key, value in snapshot.items() if key in EXCERPT_PROVENANCE}
                _journal_returned(entries)
                return entries

    @staticmethod
    def provenance(store, ids):
        if not ids or not store.db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='memory_provenance'"
        ).fetchone():
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = store.db.execute(f"SELECT id, snapshot FROM memory_provenance WHERE id IN ({placeholders})", ids)
        return {row["id"]: json.loads(row["snapshot"]) for row in rows}

    @staticmethod
    def snapshot_entry(cell):
        return {"id": cell["id"], "text": cell["text"], "createdAt": cell["added_time"]}

    def inspect(self, instance_id, entry_id, *, attribution=None):
        if instance_id not in self.attachments and ID.fullmatch(entry_id) is None:
            raise KeyError(entry_id)
        with self.open(instance_id) as store:
            with store.db:
                store.db.execute("BEGIN")
                first = store.recall(entry_id)
                if instance_id in self.attachments:
                    adjacent = store.db.execute(
                        "SELECT src, dst, relation FROM links WHERE src = ? OR dst = ? "
                        "ORDER BY src, dst, relation LIMIT 64",
                        (entry_id, entry_id),
                    ).fetchall()
                    ids = {entry_id, *(row[key] for row in adjacent for key in ("src", "dst"))}
                    cells = []
                    for cell_id in sorted(ids):
                        row = store.db.execute(
                            "SELECT length FROM memories WHERE id = ?", (cell_id,)
                        ).fetchone()
                        if row is not None:
                            cells.append({"id": cell_id, "bytes": row["length"]})
                    for cell in cells:
                        self._record_access(instance_id, cell["id"], "inspect", attribution)
                    return {
                        **self.snapshot_entry(first),
                        "source": first["source"],
                        "eventTime": first["event_time"],
                        "cells": cells,
                        "links": [
                            {"source": row["src"], "target": row["dst"], "relation": row["relation"]}
                            for row in adjacent
                        ],
                    }
                cells = store.db.execute(
                    "SELECT id, length FROM memories WHERE cluster = ? ORDER BY id", (entry_id,)
                ).fetchall()
                links = store.db.execute(
                    """SELECT src, dst, relation FROM links
                    JOIN memories ON links.src = memories.id WHERE cluster = ?
                    ORDER BY src, dst, relation""",
                    (entry_id,),
                ).fetchall()
                snapshot = self.provenance(store, [entry_id]).get(entry_id)
                from dream_recall import verified_message
                message = verified_message(self, store, instance_id, entry_id, first['source'])
                for row in cells:
                    self._record_access(instance_id, row["id"], "inspect", attribution)
                return {
                    **self.entry(store, first),
                    **({'message': message} if message else {}),
                    **({"provenance": snapshot} if snapshot is not None else {}),
                    "source": first["source"],
                    "eventTime": first["event_time"],
                    "cells": [{"id": row["id"], "bytes": row["length"]} for row in cells],
                    "links": [
                        {"source": row["src"], "target": row["dst"], "relation": row["relation"]}
                        for row in links
                    ],
                }

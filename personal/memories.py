"""App-managed instances backed by the native Mycelium memory store."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import storage_authority as authority
from storage_authority import coordinated, reading
import unicodedata
from uuid import uuid4

_WINDOWS = sys.platform == "win32"

ID = re.compile(r"[a-f0-9]{32}")
MAX_TEXT_BYTES = 4096
MAX_MESSAGE_BYTES = 4 * 1024 * 1024
RECENT_LIMIT = 16
CATALOG_ID = 0x43524D31
PROVENANCE_SCHEMA = """CREATE TABLE IF NOT EXISTS memory_provenance (
    id TEXT PRIMARY KEY REFERENCES memories(id), snapshot TEXT NOT NULL
)"""
EXCERPT_PROVENANCE = {
    "scopeId", "origin", "identity", "runtime", "provider", "modelProvider", "model", "effort",
    "turnId", "startedAt", "completedAt", "messageAt", "ingestedAt", "derivedMemory",
}
MANIFEST_KIND = "control-room.mycelium"
MANIFEST_VERSION = 1
STORE_FORMAT = "control-room.mycelium.store"
BACKUP_INTERVAL_HOURS = 24 * 7
BACKUP_RETENTION = 3
BACKUP_KINDS = ("scheduled", "manual", "pre-restore", "migration-archive")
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


def paused(phase):
    """Keep the pre-remediation implementation unreachable until requalified."""
    def decorate(function):
        def refuse(*args, **kwargs):
            raise InputError(f"Operation disabled pending storage safety phase {phase}.")
        return refuse
    return decorate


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
        backup_dev INTEGER, backup_ino INTEGER
    )""")
    stored = {row[1] for row in db.execute("PRAGMA table_info(storage_settings)")}
    for column in ("volume_dev", "volume_ino", "backup_dev", "backup_ino"):
        if column not in stored:
            db.execute(f"ALTER TABLE storage_settings ADD COLUMN {column} INTEGER")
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
        self.cell_reader = getattr(memory, "BIT_READER", memory.READER)
        self.cell_max_bytes = getattr(memory, "CELL_MAX_BYTES", memory.MAX_BYTES)
        self.attachments = {}
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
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
        self._mount_mycelium_root(stored)
        if not self.volume_error and self.mycelium_root != self.root:
            try:
                self._claim(self.mycelium_root, upgrade=stored is not None)
            except (OSError, ValueError) as error:
                self.volume_error = str(error)
        # First upgrade of a trusted catalog. Never re-pin a missing or
        # replaced registration on a subsequent startup.
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_enrolled'").fetchone():
                for scope, in db.execute("SELECT id FROM mycelia"):
                    try:
                        self._pin(db, scope)
                    except (OSError, ValueError, sqlite3.DatabaseError):
                        continue  # Remain unavailable until explicit recovery.
                db.execute("CREATE TABLE storage_enrolled (version INTEGER)")
                db.execute("INSERT INTO storage_enrolled VALUES (1)")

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
            root = checked_path(stored[0])
            self._check_private(root.stat())
            if authority.identity(root) != stored[1:]:
                raise InputError("The Mycelium volume changed. Reconnect the original.")
            claim = checked_database(root / ".control-room-owner")
            if claim.read_text(encoding="utf-8") != json.dumps([self._token, stored[1:]]):
                raise InputError("The Mycelium ownership record does not match.")
        except (OSError, ValueError) as error:
            self.volume_error = str(error)
            raise InputError(self.volume_error) from error
        self.volume_error = None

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
        return json.dumps([layout, slug, identity, authority.identity(directory), authority.identity(path)])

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
        """Create or verify `M` and persist its volume identity.

        A root this installation already recorded is never recreated: a missing
        or substituted directory sets `volume_error` so every write refuses
        (contract §5.4, decision D9)."""
        if self.volume_error or self.mycelium_root == self.root:
            return
        if stored is not None and stored[0] == self.mycelium_root:
            recorded_dev, recorded_ino = stored[1], stored[2]
            info = self._directory_info(self.mycelium_root)
            if info is None:
                self.volume_error = ("The Mycelium directory is not available. Reconnect the volume "
                                     "that holds the minds before writing memory.")
                return
            if (info.st_dev, info.st_ino) != (recorded_dev, recorded_ino):
                self.volume_error = ("The Mycelium directory is not the volume this installation "
                                     "recorded. Reconnect the original volume before writing memory.")
                return
            self._check_private(info)
            return
        info = self._directory_info(self.mycelium_root)
        if info is None:
            self.mycelium_root.mkdir(mode=0o700)
            info = self.mycelium_root.stat()
        self._check_private(info)
        self._record_volume(self.mycelium_root, info)

    def require_volume(self, scope=None):
        if scope is None:
            self._check_root()
            return
        try:
            with closing(self._catalog_db()) as db:
                if db.execute("SELECT 1 FROM storage_journal WHERE mind=? AND state!='done'", (scope,)).fetchone():
                    raise InputError("An incomplete storage operation requires recovery.")
                pinned = db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone()
                if not pinned or pinned[0] != self._binding(db, scope):
                    raise InputError("The registered store or identity changed. Recovery required.")
        except (OSError, ValueError) as error:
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
                    backup_retention, volume_dev, volume_ino, backup_dev, backup_ino, updated
                    FROM storage_settings WHERE singleton=1""").fetchone()
        settings = dict.fromkeys(
            ("myceliumRoot", "backupRoot", "backupIntervalHours", "backupRetention",
             "volumeDev", "volumeIno", "backupDev", "backupIno", "updated"))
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
        unavailable = {item["id"] for item in self.scan_anomalies()}
        active = self.personal_ai()
        result = []
        for scope, store_name, layout, slug, _fingerprint, identity_name in rows:
            path = self._registered_path(scope)
            exists = scope not in unavailable and path.is_file()
            legacy = self.root / f"{scope}.sqlite3"
            result.append({
                "id": scope, "name": identity_name or store_name, "layout": self.layout(scope),
                "active": bool(active and active["id"] == scope),
                "slug": slug, "path": str(path), "available": exists,
                "bytes": path.stat().st_size if exists else 0,
                "manifest": exists and self.manifest_path(scope) is not None,
                # A migrated mind whose legacy file was not yet archived (§6.8).
                "leftover": str(legacy) if self.layout(scope) == "manifest" and legacy.is_file() else None,
            })
        return result

    @reading
    def storage_status(self):
        """The Settings storage summary (contract §5.3)."""
        try:
            self._check_root()
        except InputError:
            pass
        return {
            "roots": {
                "data": str(self.root),
                "mycelium": str(self.mycelium_root),
                "legacy": self.mycelium_root == self.root,
            },
            "settings": self.storage_settings(),
            "volume": {"ok": self.volume_error is None, "error": self.volume_error},
            "minds": self.storage_minds(),
            "backups": self.backup_status(),
            "journal": self.journal(),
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
        self._protect(target, dry_run=True)
        stranded = [row["name"] for row in self.storage_minds() if row["layout"] == "manifest"]
        probe = target if target.is_dir() else target.parent
        try:
            usage = os.statvfs(probe)
            free_bytes = usage.f_bavail * usage.f_frsize
        except OSError:
            free_bytes = None
        plan = {
            "dryRun": bool(dry_run), "myceliumRoot": str(target), "previous": str(self.mycelium_root),
            "legacy": target == self.root, "exists": target.is_dir(), "freeBytes": free_bytes,
            "mindsToMigrate": stranded,
        }
        if target == self.mycelium_root:
            return {**plan, "changed": False}
        if dry_run:
            return {**plan, "changed": False}
        if stranded:
            raise InputError("Migrate the minds in the current Mycelium directory before changing it.")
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
            self._record_volume(target, info)
        else:
            with closing(self._catalog_db()) as db, db:
                db.execute("""UPDATE storage_settings SET mycelium_root=NULL, volume_dev=NULL,
                    volume_ino=NULL, updated=? WHERE singleton=1""",
                    (datetime.now(timezone.utc).isoformat(),))
        self.mycelium_root = target
        self.volume_error = None
        return {**plan, "changed": True}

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
            "root": str(self.backup_root()),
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
        if root is not None:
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
            if destination == self.mycelium_root / "backups" and not policy["external"]:
                self._write_backup_settings(policy, None)
                return self.backup_policy()
            if any(self._overlap(destination, base) for base in (self.root, self.mycelium_root, self.source)):
                raise InputError("Choose a backup folder separate from memory, data and source directories.")
            self._protect(destination)
            info = self._directory_info(destination)
            if destination == Path(policy["root"]) and policy["external"]:
                settings = self.storage_settings()
                if info is None or (info.st_dev, info.st_ino) != (settings["backupDev"], settings["backupIno"]):
                    raise InputError("The recorded backup volume is unavailable.")
            if info is None:
                destination.mkdir(mode=0o700)
                info = destination.stat()
            policy["root"] = str(destination)
            policy["external"] = True
            identity = (info.st_dev, info.st_ino)
        elif policy["external"]:
            settings = self.storage_settings()
            identity = (settings.get("backupDev"), settings.get("backupIno"))
        self._write_backup_settings(policy, identity)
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

    @staticmethod
    def _store_counts(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise InputError("The memory store failed its integrity check.")
            memories = db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            links = db.execute("SELECT COUNT(*) FROM links").fetchone()[0]
        return {"memories": int(memories), "links": int(links)}

    def _archive_manifest(self, scope, identity, snapshot):
        """The manifest member of an archive: the on-disk one, else a legacy record."""
        on_disk = self.manifest_path(scope)
        data = self.read_manifest(on_disk) if on_disk is not None else None
        store = {"engine": "sqlite", "path": f"{scope}.sqlite3", "format": STORE_FORMAT,
                 "bytes": snapshot.stat().st_size, "integrity": file_digest(snapshot)}
        if data is not None:
            return {**data, "store": store}
        now = datetime.now(timezone.utc).isoformat()
        return {
            "kind": MANIFEST_KIND, "version": MANIFEST_VERSION, "id": scope,
            "identity": dict(identity), "created": now, "updated": now, "store": store,
            "origin": {"kind": "legacy", "source": None, "migratedAt": None},
            "volume": {"dev": snapshot.stat().st_dev},
        }

    @staticmethod
    def _extract(archive, destination):
        """Extract an archive, refusing member names that escape the destination."""
        with tarfile.open(archive, "r:gz") as tar:
            names = set(tar.getnames())
            try:
                tar.extractall(destination, filter="data")
            except TypeError:  # Python < 3.11.4 has no extraction filter
                tar.extractall(destination)
        return names

    def _verify_archive(self, archive, member, counts):
        with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".verify-") as check:
            names = self._extract(archive, check)
            if names != {member, "manifest.json", "meta.json"}:
                raise InputError("The backup archive has unexpected contents.")
            extracted = Path(check) / member
            if not extracted.is_file() or self._store_counts(extracted) != counts:
                raise InputError("The backup archive does not match the live store.")

    @coordinated
    def backup_mind(self, scope, *, kind="manual"):
        """Archive one mind's store, manifest and metadata (contract §7)."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a mind to back up.")
        if kind not in BACKUP_KINDS:
            raise InputError("Unknown backup kind.")
        self.require_volume(scope)
        identity = self._identity_row(scope)
        if not identity:
            raise InputError("Choose a registered mind to back up.")
        store = self.store_path(scope)
        if not store.is_file():
            raise InputError("The mind's memory store is missing.")
        policy = self.backup_policy()
        settings = self.storage_settings()
        if settings.get("backupRoot"):
            self._protect(Path(policy["root"]))
            root_info = self._directory_info(Path(policy["root"]))
            if root_info is None:
                raise InputError("The backup folder is not available. Reconnect the drive that holds it.")
            if (settings.get("backupDev"), settings.get("backupIno")) != (root_info.st_dev, root_info.st_ino):
                raise InputError("The backup folder is not the volume this installation recorded. "
                                 "Reconnect the original drive.")
        else:
            self._check_root()
        backup_root = checked_path(Path(policy["root"]))
        if not policy["external"]:
            backup_root.mkdir(mode=0o700, exist_ok=True)
            if backup_root.stat().st_dev != self.mycelium_root.stat().st_dev:
                raise InputError("The default backup folder crosses a volume boundary.")
        destination = checked_path(backup_root / scope)
        destination.mkdir(mode=0o700, exist_ok=True)
        if destination.stat().st_dev != backup_root.stat().st_dev:
            raise InputError("Backup folder crosses a volume boundary.")
        usage = os.statvfs(destination)
        if usage.f_bavail * usage.f_frsize < 3 * store.stat().st_size:
            raise InputError("Not enough free space on the backup destination.")
        now = datetime.now(timezone.utc)
        member = f"{scope}.sqlite3"
        final = destination / f"mycelium-{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:6]}.tar.gz"
        partial = destination / f"{final.name}.partial"
        try:
            with tempfile.TemporaryDirectory(dir=destination, prefix=".backup-") as work:
                work = Path(work)
                snapshot = work / member
                with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as source:
                    with closing(sqlite3.connect(snapshot)) as target:
                        source.backup(target)
                counts = self._store_counts(snapshot)
                manifest = json.dumps(self._archive_manifest(scope, identity, snapshot),
                                      indent=2, sort_keys=True).encode("utf-8") + b"\n"
                meta = json.dumps({
                    "id": scope, "identity": identity, "name": identity.get("name") or scope,
                    "format": STORE_FORMAT, "version": MANIFEST_VERSION, "created": now.isoformat(),
                    "bytes": snapshot.stat().st_size, "counts": counts, "completeness": "complete",
                    "appVersion": APP_VERSION,
                    "sha256": {"manifest.json": sha256(manifest).hexdigest(), member: file_digest(snapshot)},
                }, indent=2, sort_keys=True).encode("utf-8") + b"\n"
                (work / "manifest.json").write_bytes(manifest)
                (work / "meta.json").write_bytes(meta)
                with tarfile.open(partial, "w:gz") as tar:
                    tar.add(snapshot, arcname=member)
                    tar.add(work / "manifest.json", arcname="manifest.json")
                    tar.add(work / "meta.json", arcname="meta.json")
                self._verify_archive(partial, member, counts)
            os.replace(partial, final)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        row = {"mind": scope, "path": str(final), "kind": kind, "created": now.isoformat(),
               "bytes": final.stat().st_size, "verified": datetime.now(timezone.utc).isoformat(),
               "sha256": file_digest(final)}
        with closing(self._catalog_db()) as db, db:
            db.execute("INSERT OR REPLACE INTO backup_index VALUES (?,?,?,?,?,?,?)",
                       (row["mind"], row["path"], row["kind"], row["created"], row["bytes"],
                        row["verified"], row["sha256"]))
        return row

    @paused(3)
    def prune_backups(self, scope):
        """Keep the newest `retention` verified archives; never the last one (§7)."""
        retention = max(1, int(self.backup_policy()["retention"]))
        prunable = [row for row in self.backup_index(scope)
                    if row["kind"] in ("scheduled", "manual") and row["verified"]]
        removed = []
        while len(prunable) > retention:
            oldest = prunable.pop(0)
            Path(oldest["path"]).unlink(missing_ok=True)
            with closing(self._catalog_db()) as db, db:
                db.execute("DELETE FROM backup_index WHERE mind=? AND path=?", (scope, oldest["path"]))
            removed.append(oldest["path"])
        return removed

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
        policy = self.backup_policy()
        index = self.backup_index()
        minds = []
        for row in self.storage_minds():
            archives = [item for item in index if item["mind"] == row["id"]]
            verified = [item for item in archives if item["verified"]]
            last = verified[-1] if verified else None
            minds.append({**row,
                          "destination": str(Path(policy["root"]) / row["id"]),
                          "lastBackup": last["created"] if last else None,
                          "verified": len(verified),
                          "archives": archives})
        return {"policy": policy, "minds": minds, "manualOnly": True}

    @paused(3)
    def restore_backup(self, scope, archive):
        """Replace a mind's store from one of its verified archives (§7).

        A pre-restore snapshot is taken first, so the replaced state stays
        recoverable; a legacy mind is restored in place at `D`."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a mind to restore.")
        self.require_volume(scope)
        recorded = next((row for row in self.backup_index(scope) if row["path"] == str(archive)), None)
        if recorded is None or not recorded["verified"]:
            raise InputError("Choose a verified archive recorded for this mind.")
        source = checked_path(Path(archive))
        if not source.is_file():
            raise InputError("The chosen archive is missing.")
        target = self.store_path(scope)
        member = f"{scope}.sqlite3"
        staging_parent = self.mycelium_root if self.layout(scope) == "manifest" else self.root
        with tempfile.TemporaryDirectory(dir=staging_parent, prefix=".restore-") as staging:
            names = self._extract(source, staging)
            if member not in names:
                raise InputError("The archive does not contain this mind's memory store.")
            staged = Path(staging) / member
            counts = self._store_counts(staged)
            if not self._valid_store(staged):
                raise InputError("The archive's store is not a compatible memory store.")
            self.backup_mind(scope, kind="pre-restore")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            for suffix in ("-journal", "-wal", "-shm"):
                Path(f"{target}{suffix}").unlink(missing_ok=True)
            os.replace(staged, target)
        if self.layout(scope) == "manifest":
            identity = self._identity_row(scope) or {"id": "", "name": ""}
            fingerprint = self._write_manifest(
                scope, self._layout_row(scope)[1], identity,
                origin={"kind": "restored", "source": str(source),
                        "migratedAt": datetime.now(timezone.utc).isoformat()})
            with closing(self._catalog_db()) as db, db:
                db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, scope))
        return {"mind": scope, "path": str(target), "archive": str(source), "counts": counts}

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
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(detail, sort_keys=True) if detail is not None else None
        with closing(self._catalog_db()) as db, db:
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
        """The operator-visible dry-run plan; writes no state (contract §6.1)."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a mind to migrate.")
        journal = self._journal_row(scope, "migrate")
        resuming = journal is not None and journal["state"] in ("copy", "invalid", "manifest", "switched")
        if self.layout(scope) == "manifest" and not resuming:
            raise InputError("That mind already uses the Mycelium directory layout.")
        if self.mycelium_root == self.root:
            raise InputError("Configure a separate Mycelium directory before migrating a mind.")
        self.require_volume(scope)
        self.require_volume()
        detail = (journal or {}).get("detail") or {}
        source = Path(detail["source"]) if resuming and detail.get("source") else self.store_path(scope)
        if not source.is_file():
            raise InputError("The mind's memory store is missing.")
        identity = self._identity_row(scope) or {"id": "", "name": ""}
        name = identity.get("name") or scope
        slug = detail.get("slug") if resuming else None
        if not slug:
            with closing(self._catalog_db()) as db:
                slug = self._allocate_slug(db, name)
        directory = self.mycelium_root / slug
        target = directory / "store.sqlite3"
        owner = self.read_manifest(directory / "manifest.json")
        conflict = (owner is not None and owner.get("id") != scope) or (
            not resuming and (target.exists() or (directory / "manifest.json").exists()))
        try:
            usage = os.statvfs(self.mycelium_root)
            free_bytes = usage.f_bavail * usage.f_frsize
        except OSError:
            free_bytes = None
        size = source.stat().st_size
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return {
            "dryRun": True, "mind": scope, "name": name, "layout": self.layout(scope),
            "source": str(source), "target": str(target), "slug": slug,
            "bytes": size, "freeBytes": free_bytes,
            "sufficient": free_bytes is None or free_bytes >= 2 * size,
            "conflict": conflict, "resuming": resuming,
            "archive": str(directory / "archive" / f"legacy-{stamp}.sqlite3"),
            "writers": list(MIGRATION_WRITERS),
            "journal": journal,
        }

    @paused(2)
    def migrate_mind(self, scope, *, confirm=False):
        """Move one mind's store into `M/<slug>/` (contract §6).

        Durable and resumable: each step is journalled before the next, so a
        re-run after a power loss continues from the recorded state instead of
        starting over or falling back to the legacy file."""
        if confirm is not True:
            raise InputError("Confirm the migration before it moves the mind's memory store.")
        plan = self.migration_plan(scope)
        if plan["conflict"]:
            raise InputError("The target Mycelium directory already belongs to another mind.")
        if not plan["sufficient"]:
            raise InputError("Not enough free space in the Mycelium directory for the migration.")
        journal = plan["journal"] or {}
        state = journal.get("state")
        if state == "done":
            raise InputError("That mind is already stored in the Mycelium directory.")
        slug = plan["slug"]
        directory = self.mycelium_root / slug
        target = directory / "store.sqlite3"
        source = Path(plan["source"])
        detail = {"slug": slug, "source": str(source), "target": str(target)}
        fingerprint = (journal.get("detail") or {}).get("fingerprint")
        with self.quiesce(scope):
            if state not in ("manifest", "switched"):
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._check_private(directory.stat())
                self._journal_write(scope, "migrate", "copy", detail)
                self._migration_copy(source, target)
                try:
                    self._migration_validate(source, target)
                except InputError:
                    self._journal_write(scope, "migrate", "invalid", detail)
                    raise
                identity = self._identity_row(scope) or {"id": "", "name": ""}
                fingerprint = self._migration_manifest(scope, slug, identity, source)
                self._journal_write(scope, "migrate", "manifest", {**detail, "fingerprint": fingerprint})
            if state != "switched":
                self._migration_switch(scope, slug, fingerprint)
                self._journal_write(scope, "migrate", "switched", {**detail, "fingerprint": fingerprint})
            self._migration_verify(scope)
            archive = self._migration_archive(scope, source, directory)
            self._journal_write(scope, "migrate", "done", {**detail, "archive": archive})
        return {**plan, "dryRun": False, "layout": "manifest", "archive": archive,
                "journal": self._journal_row(scope, "migrate")}

    def _migration_copy(self, source, target):
        """A consistent snapshot through the SQLite backup API, never a file copy (§6.3)."""
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A resumed migration overwrites its own partial target; the store is
        # rebuilt from the source through the backup API, never patched in place.
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as origin:
            with closing(sqlite3.connect(target)) as destination:
                origin.backup(destination)
        self._fsync_directory(target.parent)

    def _migration_validate(self, source, target):
        """Integrity, schema, counts and a side-effect-free recall (§6.4)."""
        if not self._valid_store(target):
            raise InputError("The copied store is not a compatible memory store.")
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] == CATALOG_ID:
                raise InputError("The copied file is a Control Room catalog, not a memory store.")
        if self._store_counts(target) != self._store_counts(source):
            raise InputError("The copied store does not match the source.")
        with closing(self.store_type(target)) as store:
            self.retrieval.setup(store)
            first = store.db.execute("SELECT id FROM memories LIMIT 1").fetchone()
            if first is not None:
                store.recall(first["id"])

    def _migration_manifest(self, scope, slug, identity, source):
        """Write the self-describing manifest after the copy is validated (§6.5)."""
        return self._write_manifest(scope, slug, identity, origin={
            "kind": "migrated", "source": str(source),
            "migratedAt": datetime.now(timezone.utc).isoformat()})

    def _migration_switch(self, scope, slug, fingerprint):
        """One catalog transaction: the registry now resolves the mind under `M` (§6.6)."""
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE mycelia SET layout='manifest', slug=?, manifest_fingerprint=? WHERE id=?",
                       (slug, fingerprint, scope))

    def _migration_verify(self, scope):
        """Reopen through the normal resolution path and confirm the new layout (§6.7)."""
        if self.layout(scope) != "manifest":
            raise InputError("The registry did not switch the mind to the Mycelium layout.")
        path = self.store_path(scope)
        if not path.is_file():
            raise InputError("The migrated memory store is missing.")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise InputError("The migrated memory store failed its integrity check.")
        mind = next((item for item in self.minds() if item["id"] == scope), None)
        if mind is None or mind["layout"] != "manifest":
            raise InputError("The migrated mind is not reported with the Mycelium layout.")
        return mind

    def _migration_archive(self, scope, source, directory):
        """Move the legacy store into the mind's archive; never delete (§6.8)."""
        archive_dir = directory / "archive"
        archive_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = archive_dir / f"legacy-{stamp}.sqlite3"
        number = 2
        while destination.exists():
            destination = archive_dir / f"legacy-{stamp}-{number}.sqlite3"
            number += 1
        if source.is_file():
            shutil.move(str(source), str(destination))
            for suffix in ("-journal", "-wal", "-shm"):
                Path(f"{source}{suffix}").unlink(missing_ok=True)
        self._record_archive(scope, destination)
        return str(destination)

    def _record_archive(self, scope, path):
        """Record a moved legacy store in `backup_index` as `migration-archive`."""
        exists = path.is_file()
        row = {"mind": scope, "path": str(path), "kind": "migration-archive",
               "created": datetime.now(timezone.utc).isoformat(),
               "bytes": path.stat().st_size if exists else 0,
               "verified": None, "sha256": file_digest(path) if exists else None}
        with closing(self._catalog_db()) as db, db:
            db.execute("INSERT OR REPLACE INTO backup_index VALUES (?,?,?,?,?,?,?)",
                       (row["mind"], row["path"], row["kind"], row["created"], row["bytes"],
                        row["verified"], row["sha256"]))
        return row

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

    def _cleanup_paths(self, scope):
        """Store and state paths to unlink for a scope, before canonical checks.

        Deletion must remove the exact file the anomaly scanner reported, so this
        resolution tolerates a leftover or a symlinked file; every path a reader
        or writer receives still goes through `checked_database`."""
        row = self._layout_row(scope)
        if row and row[0] == "manifest":
            store = self.mycelium_root / row[1] / "store.sqlite3"
        else:
            store = self.root / f"{scope}.sqlite3"
            if row is None and self.mycelium_root != self.root:
                leftover = self.mycelium_root / f"{scope}.sqlite3"
                if leftover.is_symlink() or leftover.is_file():
                    store = leftover
        return [store, *(self.root / f"{prefix}{scope}{suffix}"
                         for prefix, suffix in STATE_KINDS.values())]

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

    def _write_manifest(self, scope, slug, identity, *, origin=None):
        """Write the mind's self-describing manifest (contract §4).

        Written after the store is durable and verified, and before the registry
        switch; it carries no credentials and no transcript text. Returns the
        fingerprint the caller must record in the catalog."""
        self.require_volume()
        if not re.fullmatch("[a-z0-9-]+", slug):
            raise InputError("Invalid Mycelium directory name.")
        directory = self.mycelium_root / slug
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

    @reading
    def discover_minds(self):
        """Preview immediate candidates only. Never register, activate or repair."""
        root = self.mycelium_root
        if not root.is_dir() or root.resolve() != root:
            return []
        stored = self._stored_mycelium_root()
        if stored and (stored[0] != root or authority.identity(root) != stored[1:]):
            return []
        with closing(self._catalog_db()) as db:
            known = dict(db.execute("SELECT id,slug FROM mycelia"))
            identities = {row[0] for row in db.execute("SELECT id FROM identities")}
        found = []
        for directory in sorted(root.iterdir()):
            if directory.is_symlink() or not directory.is_dir():
                continue
            manifest = directory / "manifest.json"
            path = directory / "store.sqlite3"
            if not manifest.exists() and not path.exists():
                continue
            item = {"path": str(directory), "available": False}
            try:
                data = self._parse_manifest(checked_database(manifest).read_bytes())
                if known.get(data["id"]) == directory.name:
                    continue
                if not self._valid_store(checked_database(path)):
                    raise InputError("Incompatible or missing memory store.")
                item.update(id=data["id"], identity=data["identity"], status="unverified")
                if data["id"] in known or data["identity"]["id"] in identities:
                    item["status"] = "conflict"
            except (OSError, ValueError) as error:
                item.update(status="invalid", error=str(error))
            found.append(item)
        for item in found:
            if "id" in item and any(other is not item and "id" in other and
                    (other["id"] == item["id"] or other["identity"]["id"] == item["identity"]["id"])
                    for other in found):
                item["status"] = "conflict"
        return found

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

    def _remove_mind_directory(self, directory):
        """Remove a mind directory this installation created inside the Mycelium root."""
        if directory.parent != self.mycelium_root or directory == self.root or not directory.is_dir():
            return
        for name in ("manifest.json", ".manifest.json.partial", "store.sqlite3",
                     "store.sqlite3-journal", "store.sqlite3-wal", "store.sqlite3-shm"):
            (directory / name).unlink(missing_ok=True)
        try:
            directory.rmdir()
        except OSError:
            pass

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
        return [{"id": scope, "name": name} for scope, name in rows
                if self.store_path(scope).is_file()]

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
                if source_id is None:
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
                    if not self.store_path(source_id).is_file():
                        raise InputError("The selected memory store is missing.")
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
            if not self.store_path(scope).is_file():
                raise InputError("That mind's memory store is missing.")
            active = self._personal_ai(db)
            if active is None:
                raise InputError("Start a mind before switching.")
            if active[0] != scope:
                db.execute("UPDATE personal_ai SET scope=? WHERE singleton=1", (scope,))
        return self._scope_row(scope, row[1], {"id": row[0], "name": row[1]})

    @staticmethod
    def _valid_store(path):
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                return db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                ).fetchone() is not None
        except sqlite3.Error:
            return False

    @reading
    def scan_anomalies(self):
        """Report unregistered, missing, invalid, orphaned or unavailable stores."""
        with closing(self._catalog_db()) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    mycelia.manifest_fingerprint,
                    CASE WHEN identity_bindings.scope IS NULL THEN 0 ELSE 1 END
                FROM mycelia LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
        known = {row[0] for row in rows}
        anomalies = []
        for scope, name, layout, slug, fingerprint, bound in rows:
            path = self._registered_path(scope)
            try:
                self.require_volume(scope)
                exists = path.is_file()
            except (OSError, ValueError) as error:
                anomalies.append({"id": scope, "name": name, "kind": "volume",
                                  "hasStore": False, "bytes": 0, "error": str(error)})
                continue
            if not bound:
                anomalies.append({"id": scope, "name": name, "kind": "unregistered",
                                  "hasStore": exists, "bytes": path.stat().st_size if exists else 0})
            elif not exists or not self._valid_store(path):
                anomalies.append({"id": scope, "name": name,
                                  "kind": "missing" if not exists else "invalid",
                                  "hasStore": exists, "bytes": path.stat().st_size if exists else 0})
        seen = set()
        directories = [self.root]
        # Orphan reporting is a bounded read-only preview on the recorded
        # volume. A foreign claim still forbids all registration and writes.
        stored = self._stored_mycelium_root()
        if (stored and self.mycelium_root == stored[0] and stored[0].is_dir()
                and stored[0].resolve() == stored[0] and authority.identity(stored[0]) == stored[1:]):
            directories.append(stored[0])
        for directory in directories:
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir()):
                match = re.fullmatch(r"([a-f0-9]{32})\.sqlite3", path.name)
                if match and match[1] not in known and not path.is_symlink() and path.is_file() and path not in seen:
                    seen.add(path)
                    anomalies.append({"id": match[1], "name": "", "kind": "orphan",
                                      "hasStore": True, "bytes": path.stat().st_size})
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

    @paused(2)
    def delete_anomaly(self, scope):
        """Delete a leftover/broken store and its associated runtime files."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a memory store to delete.")
        anomaly = next((item for item in self.scan_anomalies() if item["id"] == scope), None)
        if anomaly is None:
            raise InputError("That memory store is not a leftover or broken store.")
        active = self.personal_ai()
        if active and active["id"] == scope:
            raise InputError("The active mind cannot be deleted here.")
        self.require_volume(scope)
        stored_layout = self._layout_row(scope)
        with closing(self._catalog_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            bound = db.execute("SELECT identity FROM identity_bindings WHERE scope=?", (scope,)).fetchone()
            db.execute("DELETE FROM identity_bindings WHERE scope=?", (scope,))
            if bound:
                db.execute("DELETE FROM identities WHERE id=? AND NOT EXISTS "
                           "(SELECT 1 FROM identity_bindings WHERE identity=?)", (bound[0], bound[0]))
            db.execute("UPDATE personal_ai SET source_scope=NULL WHERE source_scope=?", (scope,))
            db.execute("DELETE FROM mycelia WHERE id=?", (scope,))
        for base in self._cleanup_paths(scope):
            for suffix in ("", "-journal", "-wal", "-shm"):
                target = Path(f"{base}{suffix}")
                if target.is_symlink() or target.is_file():
                    target.unlink()
        if stored_layout and stored_layout[0] == "manifest":
            self._remove_mind_directory(self.mycelium_root / stored_layout[1])
        return {"id": scope, "deleted": True}

    @reading
    def validate_recall_ids(self, instance_id, ids):
        self.require_personal(instance_id)
        if not isinstance(ids, (list, tuple)) or len(ids) > 16 or not all(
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

    def memories(self, instance_id, query="", *, limit=RECENT_LIMIT):
        attached = instance_id in self.attachments
        with self.open(instance_id) as store:
            with store.db:
                store.db.execute("BEGIN")
                if query.strip():
                    if attached and not store.db.execute(
                        "SELECT 1 FROM pragma_table_list WHERE name='descriptors' AND type='table'"
                    ).fetchone():
                        return []
                    first_cells = self.retrieval.find(store, query, limit=limit, links=True)["memories"]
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
                if attached:
                    return [self.snapshot_entry(cell) for cell in first_cells]
                entries = [self.entry(store, cell) for cell in first_cells]
                provenance = self.provenance(store, [entry["id"] for entry in entries])
                for entry in entries:
                    snapshot = provenance.get(entry["id"])
                    if snapshot is not None:
                        entry["provenance"] = {key: value for key, value in snapshot.items() if key in EXCERPT_PROVENANCE}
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

    def inspect(self, instance_id, entry_id):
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

"""App-managed instances backed by the native Mycelium memory store."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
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
        backup_retention INTEGER, volume_dev INTEGER, volume_ino INTEGER, updated TEXT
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
        self._layouts = {}

        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _WINDOWS and self.root.stat().st_mode & 0o077:
            raise ValueError("The data directory must be private to its owner (chmod 700).")
        self.catalog = checked_database(self.root / "control-room.sqlite3")
        if self.catalog.exists():
            with closing(sqlite3.connect(self.catalog.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA application_id").fetchone()[0] != CATALOG_ID:
                    raise ValueError("The data directory does not contain a Control Room catalog.")
        elif any(self.root.iterdir()):
            raise ValueError("Choose an empty directory for Control Room data.")
        with closing(sqlite3.connect(self.catalog)) as db, db:
            ensure_catalog(db)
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
                effective = self.root
        self.mycelium_root = self.root if effective is None else effective
        self._validate_mycelium_root(self.mycelium_root)
        self._mount_mycelium_root(stored)
        with closing(sqlite3.connect(self.catalog)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for marker in self.root.glob(".setup-*"):
                instance_id = marker.name.removeprefix(".setup-")
                if ID.fullmatch(instance_id):
                    registered = db.execute("SELECT 1 FROM mycelia WHERE id=?", (instance_id,)).fetchone()
                    self.clear_setup(marker, instance_id, registered=bool(registered))
        from memory_access import MemoryAccess
        self.memory_access = MemoryAccess(self.catalog)
        self.discover_minds()
        used_names = {name_key(item["name"]) for item in self.list()}
        for attachment in attachments:
            raw_name, separator, raw_path = attachment.partition("=")
            if not separator or not Path(raw_path).is_absolute():
                raise InputError("Use --attach 'Name=/absolute/path-to-snapshot.sqlite3'.")
            name = clean_name(raw_name)
            path = checked_database(Path(raw_path))
            if path.is_relative_to(self.root) or path.is_relative_to(source):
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

    def _layout_row(self, scope):
        """Return (layout, slug) for a registered scope, or None when it has no row.

        Only registered scopes are cached, so a scope that is registered later
        (adopt, restore) can never be served from a stale miss."""
        cached = self._layouts.get(scope)
        if cached is not None:
            return cached
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            row = db.execute("SELECT layout, slug FROM mycelia WHERE id=?", (scope,)).fetchone()
        if row is None:
            return None
        entry = ("manifest", row[1] or None) if row[0] == "manifest" and row[1] else ("legacy", None)
        self._layouts[scope] = entry
        return entry

    def _remember_layout(self, scope, layout, slug):
        self._layouts[scope] = (layout, slug) if layout == "manifest" and slug else ("legacy", None)

    # --- Mycelium root configuration and volume guard (contract §3.1, §5.4) --

    def _stored_mycelium_root(self):
        """The root recorded in the catalog, with its durable volume identity."""
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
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
        if not _WINDOWS and info.st_mode & 0o077:
            raise ValueError("The Mycelium directory must be private to its owner (chmod 700).")

    def _record_volume(self, path, info):
        """Persist the effective root and its `(st_dev, st_ino)` identity durably."""
        now = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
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
            if recorded_dev is not None and (info.st_dev, info.st_ino) != (recorded_dev, recorded_ino):
                self.volume_error = ("The Mycelium directory is not the volume this installation "
                                     "recorded. Reconnect the original volume before writing memory.")
                return
            self._check_private(info)
            if recorded_dev is None:
                self._record_volume(self.mycelium_root, info)
            return
        info = self._directory_info(self.mycelium_root)
        if info is None:
            self.mycelium_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self.mycelium_root.stat()
        self._check_private(info)
        self._record_volume(self.mycelium_root, info)

    def require_volume(self, scope=None):
        """Refuse a write that touches `M` when it is missing or substituted.

        With a scope, only a mind stored under `M` is guarded: a legacy mind's
        store sits at `D` and stays writable (contract §5.4)."""
        row = self._layout_row(scope) if scope is not None else None
        if scope is not None and (row is None or row[0] != "manifest"):
            return
        if self.volume_error:
            raise InputError(self.volume_error)
        if row is not None and self._directory_info(self.mycelium_root / row[1]) is None:
            raise InputError("The mind's Mycelium directory is missing. Reconnect the volume that holds it.")

    def storage_settings(self):
        row = None
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_settings'"
            ).fetchone():
                row = db.execute("""SELECT mycelium_root, backup_root, backup_interval_hours,
                    backup_retention, volume_dev, volume_ino, updated
                    FROM storage_settings WHERE singleton=1""").fetchone()
        settings = dict.fromkeys(
            ("myceliumRoot", "backupRoot", "backupIntervalHours", "backupRetention",
             "volumeDev", "volumeIno", "updated"))
        if row:
            settings.update(dict(zip(settings, row)))
        return settings

    def storage_minds(self):
        """Every registered mind with its layout, path and availability, for Settings."""
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    mycelia.manifest_fingerprint, identities.name
                FROM mycelia LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                LEFT JOIN identities ON identities.id=identity_bindings.identity
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
        unavailable = {item["id"] for item in self.scan_anomalies() if item["kind"] == "volume"}
        result = []
        for scope, store_name, layout, slug, _fingerprint, identity_name in rows:
            self._remember_layout(scope, layout, slug)
            path = self.store_path(scope)
            exists = path.is_file()
            result.append({
                "id": scope, "name": identity_name or store_name, "layout": self.layout(scope),
                "slug": slug, "path": str(path), "available": exists and scope not in unavailable,
                "bytes": path.stat().st_size if exists else 0,
                "manifest": self.manifest_path(scope) is not None,
            })
        return result

    def storage_status(self):
        """The Settings storage summary; backup and journal state arrive in stages 3-4."""
        return {
            "roots": {
                "data": str(self.root),
                "mycelium": str(self.mycelium_root),
                "legacy": self.mycelium_root == self.root,
            },
            "settings": self.storage_settings(),
            "volume": {"ok": self.volume_error is None, "error": self.volume_error},
            "minds": self.storage_minds(),
            "backups": None,
            "journal": None,
        }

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
        self._validate_mycelium_root(target)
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
        if target != self.root:
            info = self._directory_info(target)
            if info is None:
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                info = target.stat()
            self._check_private(info)
            self._record_volume(target, info)
        else:
            with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
                db.execute("""UPDATE storage_settings SET mycelium_root=NULL, volume_dev=NULL,
                    volume_ino=NULL, updated=? WHERE singleton=1""",
                    (datetime.now(timezone.utc).isoformat(),))
        self.mycelium_root = target
        self.volume_error = None
        return {**plan, "changed": True}

    def layout(self, scope):
        row = self._layout_row(scope)
        return row[0] if row else "legacy"

    def store_path(self, scope):
        """The one authoritative writable path of a mind's memory store."""
        row = self._layout_row(scope)
        if row and row[0] == "manifest":
            return checked_database(self.mycelium_root / row[1] / "store.sqlite3")
        return checked_database(self.root / f"{scope}.sqlite3")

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

    def write_manifest(self, scope, slug, identity, *, origin=None):
        """Write the mind's self-describing manifest (contract §4).

        Written after the store is durable and verified, and before the registry
        switch; it carries no credentials and no transcript text. Returns the
        fingerprint the caller must record in the catalog."""
        self.require_volume(scope)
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
                      "bytes": info.st_size, "integrity": file_digest(path)},
            "origin": origin or existing.get("origin")
                      or {"kind": "native", "source": None, "migratedAt": None},
            "volume": {"dev": self.mycelium_root.stat().st_dev},
        }
        payload = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        temporary = directory / ".manifest.json.partial"
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, directory / "manifest.json")
        self._fsync_directory(directory)
        return sha256(payload.encode("utf-8")).hexdigest()

    def discover_minds(self):
        """Adopt mind directories that carry a manifest but no registry row.

        This is how a fresh data root is pointed at an existing Mycelium root:
        identity and store id come from the manifest, so a copied directory stays
        the same mind. A store without a manifest is left alone and reported by
        `scan_anomalies` instead."""
        if self.volume_error or not self.mycelium_root.is_dir():
            return []
        found = []
        for directory in sorted(self.mycelium_root.iterdir()):
            manifest = self.read_manifest(directory / "manifest.json")
            if manifest is None:
                continue
            if manifest.get("version") != MANIFEST_VERSION:
                raise ValueError(f"Unsupported Mycelium manifest version in {directory}.")
            scope = manifest.get("id")
            declared = manifest.get("store")
            if not isinstance(scope, str) or not ID.fullmatch(scope) or not isinstance(declared, dict):
                continue
            if declared.get("path") != "store.sqlite3" or not (directory / "store.sqlite3").is_file():
                continue
            found.append((scope, directory.name, manifest))
        if not found:
            return []
        adopted = []
        with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for scope, slug, manifest in found:
                if db.execute("SELECT 1 FROM mycelia WHERE id=?", (scope,)).fetchone():
                    self._remember_layout(scope, "manifest", slug)
                    continue
                snapshot = manifest.get("identity")
                snapshot = snapshot if isinstance(snapshot, dict) else {}
                name = snapshot.get("name")
                name = name.strip()[:120] if isinstance(name, str) else ""
                name = name or f"Mind {scope[:8]}"
                if any(unicodedata.category(c).startswith("C") or c in "/\\" for c in name) or name in {".", ".."}:
                    name = f"Mind {scope[:8]}"
                normalized = name_key(name)
                if db.execute("SELECT 1 FROM mycelia WHERE normalized_name=?", (normalized,)).fetchone():
                    name = f"{name} ({slug})"
                    normalized = name_key(name)
                db.execute("INSERT INTO mycelia (id, name, normalized_name, layout, slug) VALUES (?,?,?,?,?)",
                           (scope, name, normalized, "manifest", slug))
                identity_id = snapshot.get("id")
                if (not isinstance(identity_id, str) or not ID.fullmatch(identity_id)
                        or db.execute("SELECT 1 FROM identities WHERE id=?", (identity_id,)).fetchone()):
                    identity_id = uuid4().hex
                db.execute("INSERT INTO identities VALUES (?,?)", (identity_id, name))
                db.execute("INSERT INTO identity_bindings VALUES (?,?)", (scope, identity_id))
                adopted.append(scope)
                self._remember_layout(scope, "manifest", slug)
            if adopted and self._personal_ai(db) is None:
                db.execute("INSERT INTO personal_ai VALUES (1,?,NULL)", (adopted[0],))
        return adopted

    def _new_store(self, db, scope, name):
        """Reserve a store location for a new mind under the current root policy."""
        if self.mycelium_root == self.root:
            return "legacy", None, checked_database(self.root / f"{scope}.sqlite3")
        self.require_volume()
        slug = mind_slug(name)
        number = 2
        while (db.execute("SELECT 1 FROM mycelia WHERE slug=?", (slug,)).fetchone()
               or (self.mycelium_root / slug).exists()):
            slug = f"{mind_slug(name)}-{number}"
            number += 1
        return "manifest", slug, checked_database(self.mycelium_root / slug / "store.sqlite3")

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
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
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
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            result = self._personal_ai(db)
            if not result:
                return None
            scope, identity_id, name, _ = result
            return self._scope_row(scope, name, {"id": identity_id, "name": name})

    def rename_personal_ai(self, name):
        """Rename the active mind in place.

        Only the bound identity's display name changes: the memory store, the
        scope id and the identity id are all preserved, so the mind's Mycelium
        and history are untouched."""
        name = clean_name(name)
        with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = self._personal_ai(db)
            if active is None:
                raise InputError("Start a mind before renaming it.")
            scope, identity_id, _, _ = active
            db.execute("""UPDATE identities SET name=? WHERE id=(
                SELECT identity FROM identity_bindings JOIN personal_ai
                ON personal_ai.scope=identity_bindings.scope WHERE personal_ai.singleton=1)""", (name,))
            row = db.execute("SELECT layout, slug FROM mycelia WHERE id=?", (scope,)).fetchone()
            if row and row[0] == "manifest" and row[1] and self.store_path(scope).is_file():
                # A rename is display-only; the directory is not renamed, but the
                # manifest's identity snapshot is refreshed opportunistically.
                fingerprint = self.write_manifest(scope, row[1], {"id": identity_id, "name": name})
                db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, scope))
        return self._scope_row(scope, name, {"id": identity_id, "name": name})

    def legacy_candidates(self):
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            if self._personal_ai(db) is not None:
                return []
            rows = db.execute("SELECT id, name FROM mycelia ORDER BY normalized_name").fetchall()
        return [{"id": scope, "name": name} for scope, name in rows
                if self.store_path(scope).is_file()]

    def clear_setup(self, marker, instance_id, *, registered):
        checked_path(marker)
        if not registered:
            try:
                target = Path(marker.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                target = None
            if target is None or not target.is_absolute():
                target = self.root / f"{instance_id}.sqlite3"
            for suffix in ("-journal", "-wal", "-shm", ""):
                Path(f"{target}{suffix}").unlink(missing_ok=True)
            self._remove_mind_directory(target.parent)
        marker.unlink(missing_ok=True)

    def create_scope(self, name, *, personal_ai, source_id=None):
        name = clean_name(name)
        normalized_name = name_key(name)
        instance_id = source_id if source_id is not None else uuid4().hex
        identity = {"id": uuid4().hex, "name": name} if personal_ai else None
        marker = self.root / f".setup-{instance_id}"
        marked = registered = False
        layout = slug = None
        try:
            with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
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
                        (self.mycelium_root / slug).mkdir(mode=0o700, exist_ok=True)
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
                    if not self.store_path(source_id).is_file():
                        raise InputError("The selected memory store is missing.")
                if identity is not None:
                    legacy = self._identity(db, instance_id)
                    if legacy and legacy["name"] == name:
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
                    fingerprint = self.write_manifest(instance_id, slug, snapshot)
                    db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, instance_id))
            registered = True
            if slug:
                self._remember_layout(instance_id, layout, slug)
        except sqlite3.IntegrityError as error:
            raise InputError("That mind name is already in use.") from error
        finally:
            if marked:
                self.clear_setup(marker, instance_id, registered=registered)
        return self._scope_row(instance_id, name, identity)

    def minds(self):
        """List registered minds that have a usable memory store."""
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    identities.id, identities.name
                FROM mycelia JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                JOIN identities ON identities.id=identity_bindings.identity
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
        active = self.personal_ai()
        active_id = active["id"] if active else None
        result = []
        for scope, _store_name, stored_layout, slug, identity_id, identity_name in rows:
            self._remember_layout(scope, stored_layout, slug)
            path = self.store_path(scope)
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

    def add_mind(self, name):
        """Create a fresh identity-bound mind without changing the active one."""
        name = clean_name(name)
        normalized_name = name_key(name)
        instance_id = uuid4().hex
        marker = self.root / f".setup-{instance_id}"
        marked = registered = False
        layout = slug = None
        try:
            with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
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
                    (self.mycelium_root / slug).mkdir(mode=0o700, exist_ok=True)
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
                    fingerprint = self.write_manifest(instance_id, slug, {"id": identity_id, "name": name})
                    db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, instance_id))
            registered = True
            if slug:
                self._remember_layout(instance_id, layout, slug)
        except sqlite3.IntegrityError as error:
            raise InputError("That mind name is already in use.") from error
        finally:
            if marked:
                self.clear_setup(marker, instance_id, registered=registered)
        return self._scope_row(instance_id, name, {"id": identity_id, "name": name})

    def switch_mind(self, scope):
        """Point the single active-mind binding at another registered mind."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a mind.")
        with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT identities.id, identities.name
                FROM mycelia JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                JOIN identities ON identities.id=identity_bindings.identity
                WHERE mycelia.id=?""", (scope,)).fetchone()
            if row is None:
                raise KeyError(scope)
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

    def scan_anomalies(self):
        """Report unregistered, missing, invalid, orphaned or unavailable stores."""
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            rows = db.execute("""SELECT mycelia.id, mycelia.name, mycelia.layout, mycelia.slug,
                    mycelia.manifest_fingerprint,
                    CASE WHEN identity_bindings.scope IS NULL THEN 0 ELSE 1 END
                FROM mycelia LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id
                ORDER BY mycelia.normalized_name, mycelia.id""").fetchall()
        known = {row[0] for row in rows}
        anomalies = []
        for scope, name, layout, slug, fingerprint, bound in rows:
            self._remember_layout(scope, layout, slug)
            path = self.store_path(scope)
            exists = path.is_file()
            if self.layout(scope) == "manifest" and (
                    self.volume_error or (fingerprint and not self._manifest_present(scope))):
                anomalies.append({
                    "id": scope, "name": name, "kind": "volume", "hasStore": exists,
                    "bytes": path.stat().st_size if exists else 0,
                    "error": self.volume_error
                             or "The mind's manifest is missing; the volume may not be the recorded one.",
                })
                continue
            if not bound:
                anomalies.append({"id": scope, "name": name, "kind": "unregistered",
                                  "hasStore": exists, "bytes": path.stat().st_size if exists else 0})
            elif not exists or not self._valid_store(path):
                anomalies.append({"id": scope, "name": name,
                                  "kind": "missing" if not exists else "invalid",
                                  "hasStore": exists, "bytes": path.stat().st_size if exists else 0})
        seen = set()
        for directory in (self.root, self.mycelium_root):
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir()):
                match = re.fullmatch(r"([a-f0-9]{32})\.sqlite3", path.name)
                if match and match[1] not in known and path.is_file() and path not in seen:
                    seen.add(path)
                    anomalies.append({"id": match[1], "name": "", "kind": "orphan",
                                      "hasStore": True, "bytes": path.stat().st_size})
        return anomalies

    def restore_mind(self, scope, name):
        """Register a leftover store as a mind without changing the active one."""
        if not isinstance(scope, str) or not ID.fullmatch(scope):
            raise InputError("Choose a memory store to restore.")
        name = clean_name(name)
        normalized_name = name_key(name)
        self.require_volume(scope)
        path = self.store_path(scope)
        marker = self.root / f".setup-{scope}"
        marked = registered = False
        try:
            with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT name, layout, slug FROM mycelia WHERE id=?", (scope,)).fetchone()
                if db.execute("SELECT 1 FROM identity_bindings WHERE scope=?", (scope,)).fetchone():
                    raise InputError("That memory store is already a registered mind.")
                if db.execute("SELECT 1 FROM mycelia WHERE normalized_name=? AND id<>?",
                              (normalized_name, scope)).fetchone():
                    raise InputError("That mind name is already in use.")
                if any(name_key(attached_name) == normalized_name
                       for attached_name, _, _ in self.attachments.values()):
                    raise InputError("That mind name is already in use.")
                if row is None:
                    if not path.is_file():
                        raise InputError("The memory store file is missing.")
                    db.execute("INSERT INTO mycelia (id, name, normalized_name) VALUES (?,?,?)",
                               (scope, name, normalized_name))
                else:
                    db.execute("UPDATE mycelia SET name=?, normalized_name=? WHERE id=?",
                               (name, normalized_name, scope))
                if path.is_file():
                    if not self._valid_store(path):
                        raise InputError("That file is not a compatible memory store.")
                else:
                    if row is not None and row[1] == "manifest" and row[2]:
                        (self.mycelium_root / row[2]).mkdir(mode=0o700, exist_ok=True)
                    self._write_marker(marker, path)
                    marked = True
                    with closing(self.store_type(path)) as store:
                        self.retrieval.setup(store)
                identity_id = uuid4().hex
                db.execute("INSERT INTO identities VALUES (?,?)", (identity_id, name))
                db.execute("INSERT INTO identity_bindings VALUES (?,?)", (scope, identity_id))
                if path.is_file() and row is not None and row[1] == "manifest" and row[2]:
                    fingerprint = self.write_manifest(scope, row[2], {"id": identity_id, "name": name})
                    db.execute("UPDATE mycelia SET manifest_fingerprint=? WHERE id=?", (fingerprint, scope))
            registered = True
            if row is not None and row[1] == "manifest" and row[2]:
                self._remember_layout(scope, "manifest", row[2])
        except sqlite3.IntegrityError as error:
            raise InputError("That mind name is already in use.") from error
        finally:
            if marked:
                self.clear_setup(marker, scope, registered=registered)
        return self._scope_row(scope, name, {"id": identity_id, "name": name})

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
        with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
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
        self._layouts.pop(scope, None)
        return {"id": scope, "deleted": True}

    def validate_recall_ids(self, instance_id, ids):
        self.require_personal(instance_id)
        if not isinstance(ids, (list, tuple)) or len(ids) > 16 or not all(
            isinstance(item, str) and ID.fullmatch(item) for item in ids
        ):
            raise InputError("Invalid recalled memory IDs.")
        if not ids:
            return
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
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
            return self._identity(db, scope)

    @contextmanager
    def identity_guard(self, scope):
        """Keep the binding stable while accepting a turn into its scoped database."""
        self.require_personal(scope)
        with closing(sqlite3.connect(checked_database(self.catalog))) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield self._identity(db, scope)

    def require_personal(self, instance_id):
        if instance_id in self.attachments:
            raise ReadOnlyError("This attached memory store is read-only.")
        if ID.fullmatch(instance_id) is None:
            raise KeyError(instance_id)
        with closing(sqlite3.connect(checked_database(self.catalog))) as db:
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
        self.require_personal(instance_id)
        self.require_volume(instance_id)
        path = self.store_path(instance_id)
        if not path.is_file():
            raise ValueError("The selected mind's memory store is missing.")
        with closing(self.store_type(path)) as store:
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

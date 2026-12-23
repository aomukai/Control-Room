"""Offline migration under the installation's exclusive lifecycle gate.

The catalog is the authority. No recovery path opens a filename supplied by
a journal. Hidden staging directories are disposable evidence, never adopted.
"""
from contextlib import closing, contextmanager, ExitStack
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4

from memories import ID, InputError, Library, MIGRATION_WRITERS, checked_database, checked_path, file_digest
from storage_authority import identity

# Durable retirement evidence. The `migrate` done journal row is the primary
# record of a retirement; this catalog table is written in the same transaction
# so that deleting the journal row cannot make a retired source look clean
# (audit MA-4). It is also backfilled in place for migrations an older release
# completed (audit MA-2).
RETIREMENT = """CREATE TABLE IF NOT EXISTS storage_retirement (
    scope TEXT PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL,
    archive TEXT NOT NULL, archive_hash TEXT NOT NULL, generation TEXT NOT NULL,
    retired TEXT NOT NULL, detail TEXT NOT NULL)"""


def require(condition, message="Inconsistent migration evidence. Manual recovery required."):
    if not condition:
        raise InputError(message)


def record_retirement(catalog, scope, detail, retired):
    """Write the durable retirement evidence for one migrated mind.

    Called inside the transaction that also records the `done` journal row and
    the migration-archive index row, so the three cannot diverge."""
    catalog.execute(RETIREMENT)
    catalog.execute("INSERT OR REPLACE INTO storage_retirement VALUES (?,?,?,?,?,?,?,?)",
                    (scope, detail["source"], json.dumps(detail["sourceId"]), detail["archive"],
                     detail["archiveHash"], detail["generation"]["sha256"], retired,
                     json.dumps(detail, sort_keys=True)))


def retired_detail(db, scope):
    """The durable retirement evidence for a mind, or None when it is absent."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_retirement'").fetchone():
        return None
    row = db.execute("SELECT detail FROM storage_retirement WHERE scope=?", (scope,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        detail = json.loads(row[0])
    except ValueError:
        return None
    return detail if isinstance(detail, dict) else None


def backfill_retirements(db):
    """Enrol the durable retirement evidence for already-completed migrations.

    An older release wrote only the `migrate` done journal row; this first
    upgrade copies that evidence into the catalog table in place, touching no
    store byte, so deleting the journal row cannot unfence the retired source.
    Returns the number of rows written."""
    db.execute(RETIREMENT)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_journal'").fetchone():
        return 0
    written = 0
    for scope, raw, updated in db.execute("""SELECT mind, detail, updated FROM storage_journal
                                          WHERE operation='migrate' AND state='done'""").fetchall():
        if db.execute("SELECT 1 FROM storage_retirement WHERE scope=?", (scope,)).fetchone():
            continue
        try:
            detail = json.loads(raw) if raw else None
        except ValueError:
            detail = None
        if not (isinstance(detail, dict) and detail.get("version") == 2
                and isinstance(detail.get("source"), str) and isinstance(detail.get("sourceId"), list)
                and isinstance(detail.get("archive"), str) and isinstance(detail.get("archiveHash"), str)
                and isinstance(detail.get("generation"), dict)
                and isinstance(detail["generation"].get("sha256"), str)):
            continue
        record_retirement(db, scope, detail, updated or "")
        written += 1
    return written


def pin(path):
    return list(identity(checked_path(path)))


@contextmanager
def connection(path, *, lock=False):
    mode = "rw" if lock else "ro"
    with closing(sqlite3.connect(checked_database(path).as_uri() + "?mode=" + mode, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if lock else "BEGIN")
        yield db


def generation(db):
    """Fingerprint the schema and every typed row, including implicit rowids."""
    require([r[0] for r in db.execute("PRAGMA integrity_check")] == ["ok"]
            and db.execute("PRAGMA foreign_key_check").fetchone() is None,
            "Database integrity verification failed.")
    digest = sha256()
    counts = {}

    def add(row):
        digest.update((repr(tuple(row)) + "\n").encode())

    for pragma in ("application_id", "user_version", "encoding"):
        add(db.execute("PRAGMA " + pragma).fetchone())
    for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"):
        add(row)
    for name, without_rowid in db.execute(
            "SELECT name,wr FROM pragma_table_list WHERE schema='main' AND type='table' ORDER BY name"):
        table = '"' + name.replace('"', '""') + '"'
        query = "SELECT * FROM " + table if without_rowid else "SELECT rowid,* FROM " + table + " ORDER BY rowid"
        add((name,))
        count = 0
        for row in db.execute(query):
            add(row)
            count += 1
        counts[name] = count
    return {"sha256": digest.hexdigest(), "counts": counts}


def verify(lib, scope, db, store=None):
    require(all(db.execute("PRAGMA " + key).fetchone()[0] == 0 for key in ("application_id", "user_version")),
            "Unsupported Mycelium application or schema version.")
    if store is None:
        store = lib.store_type.__new__(lib.store_type)
        store.db = db
    lib.validate_snapshot(store, {lib.base_reader, lib.cell_reader})
    result = generation(db)
    tables = result["counts"]
    if "associations" in tables:
        db.execute("SELECT a,b,used,confirmed,weight,first_time,updated FROM associations LIMIT 0")
    if "memory_provenance" in tables:
        for snapshot, in db.execute("SELECT snapshot FROM memory_provenance"):
            data = json.loads(snapshot)
            require(isinstance(data, dict) and data.get("scopeId") == scope, "Foreign memory provenance.")
    for order in ("ASC", "DESC"):
        row = db.execute("SELECT id FROM memories ORDER BY id " + order + " LIMIT 1").fetchone()
        if row:
            store.recall(row[0])
    return result


def history_paths(lib, scope):
    for kind in ("chat", "workbench", "plan"):
        yield kind, lib.state_path(scope, kind)
    yield "simple", checked_database(lib.root / "simple-chat.sqlite3")


def unresolved_receipts(chat, memory):
    """Sealed conversation receipts the memory store does not resolve.

    A receipt can legitimately have no memory: bench maintenance on the live
    store (a prune back to an earlier snapshot) removes captures that older
    turns still reference. The read is a resolution test, never a write."""
    return sorted(row[0] for row in chat.execute("SELECT receipt FROM outbox WHERE state='sealed'")
                  if not memory.execute("SELECT 1 FROM memories WHERE id=?", (row[0],)).fetchone())


def require_receipts_preserved(chat, memory, recorded):
    """Every receipt the source resolved must still resolve against the copy.

    `recorded` is the pre-existing unresolved set the source carried. The gate
    preserves that state instead of demanding a history with no gap, and
    refuses a new loss: a receipt the source resolved that the destination no
    longer resolves (audit MA continuity)."""
    require(unresolved_receipts(chat, memory) == list(recorded),
            "A conversation receipt that resolved before the copy no longer resolves.")


def continuity(lib, scope, stack, origin):
    result = {}
    for kind, path in history_paths(lib, scope):
        if not path.exists():
            continue
        if kind == "plan":
            result[kind] = file_digest(path)
            continue
        db = stack.enter_context(connection(path, lock=True))
        result[kind] = generation(db)
        if kind == "chat":
            db.execute("SELECT id,turn,state,receipt FROM outbox LIMIT 0")
            # A sealed receipt with no memory is pre-existing state, not a
            # corruption. Recording it makes the existing history comparison in
            # `migrate` test preservation: every receipt the source resolves
            # must still resolve, and the unresolved set must be identical.
            # Written only when non-empty, so a mind with no gap keeps the exact
            # history an earlier release recorded.
            unresolved = unresolved_receipts(db, origin)
            if unresolved:
                result["chat_unresolved"] = unresolved
            require(not db.execute("SELECT 1 FROM turns WHERE state='running'").fetchone(),
                    "Finish active turns before migrating.")
            if "pending_decisions" in result[kind]["counts"]:
                require(not db.execute("SELECT 1 FROM pending_decisions WHERE state='starting'").fetchone(),
                        "Finish pending starts before migrating.")
    return result


def check_retired(lib, db, scope):
    """An old writer must not silently create a second history after handover.

    The `migrate` done journal row is the primary retirement record; the durable
    catalog row written in the same transaction is consulted when that journal
    row is gone, so deleting it cannot unfence the retired source (audit MA-4)."""
    row = db.execute("SELECT detail FROM storage_journal WHERE mind=? AND operation='migrate' AND state='done'",
                     (scope,)).fetchone()
    if row and row[0]:
        detail = json.loads(row[0])
    else:
        detail = retired_detail(db, scope)
    if detail is None:
        return
    require(isinstance(detail, dict) and detail.get("version") == 2 and lib.layout(scope) == "manifest")
    archive = db.execute("""SELECT bytes FROM backup_index WHERE mind=? AND path=? AND kind='migration-archive'
                         AND verified IS NOT NULL AND sha256=?""",
                         (scope, detail.get("archive"), detail.get("archiveHash"))).fetchone()
    require(archive, "Inconsistent migration evidence. Manual recovery required.")
    archive_path = checked_database(Path(detail["archive"]))
    try:
        archive_info = archive_path.stat()
    except (OSError, ValueError):
        raise InputError("The retired source's archive is missing. Manual recovery required.") from None
    # The archive's own bytes are checked, not only the index row, so a vanished,
    # truncated or substituted archive freezes the retired source instead of
    # passing silently (audit MA-1).
    require(archive_info.st_size == archive[0],
            "The retired source's archive diverged. Manual recovery required.")
    path = checked_database(lib.root / f"{scope}.sqlite3")
    try:
        source_id = pin(path)
    except (OSError, ValueError):
        raise InputError("The retired source is missing. Manual recovery required.") from None
    require(source_id == detail.get("sourceId") and isinstance(detail.get("generation"), dict)
            and isinstance(detail["generation"].get("sha256"), str),
            "The retired source changed. Manual recovery required.")
    stamp = []
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-journal")):
        if candidate.exists():
            info = candidate.stat()
            stamp.append((candidate.name, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns))
    archive_stamp = (archive_info.st_ino, archive_info.st_size,
                     archive_info.st_mtime_ns, archive_info.st_ctime_ns)
    key = (scope, detail["generation"]["sha256"], stamp, archive_stamp)
    if getattr(lib, "_retired_checked", None) != key:
        require(file_digest(archive_path) == detail["archiveHash"],
                "The retired source's archive diverged. Manual recovery required.")
        with connection(path) as source:
            require(generation(source) == detail["generation"], "Retired source diverged. Writes frozen.")
        lib._retired_checked = key


def plan(lib, scope):
    require(isinstance(scope, str) and ID.fullmatch(scope), "Choose a mind to migrate.")
    lib.require_personal(scope)
    lib.require_volume()
    require(lib.mycelium_root != lib.root, "Configure a separate Mycelium directory first.")
    source = checked_database(lib.root / f"{scope}.sqlite3")
    mind = lib.identity(scope)
    require(mind and source.is_file(), "Missing legacy store or permanent identity.")
    journal = lib._journal_row(scope, "migrate")
    state = journal["state"] if journal else None
    require(state in (None, "copy", "invalid", "manifest", "switched"), "Already migrated or unknown journal.")
    detail = journal["detail"] if journal else {}
    layout = lib.layout(scope)
    with closing(lib._catalog_db()) as db:
        require(db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone()
                == (lib._binding(db, scope),))
        require(not db.execute("SELECT 1 FROM storage_journal WHERE state!='done' AND id!=?",
                               ("migrate:" + scope,)).fetchone())
        claims = db.execute("""SELECT id,mind,operation FROM storage_journal
                             WHERE id=? OR (mind=? AND operation='migrate')""",
                            ("migrate:" + scope, scope)).fetchall()
        require(claims == ([("migrate:" + scope, scope, "migrate")] if journal else []))
        if journal:
            require(journal["id"] == "migrate:" + scope and isinstance(detail, dict)
                    and detail.get("version") == 2 and detail.get("mind") == mind
                    and detail.get("sourceId") == pin(source) and detail.get("root") == pin(lib.mycelium_root)
                    and all(isinstance(detail.get(k), str) for k in ("attempt", "slug", "stamp"))
                    and detail.get("source") == str(source) and ID.fullmatch(detail["attempt"])
                    and re.fullmatch("[a-z0-9-]+", detail.get("slug", ""))
                    and re.fullmatch("[0-9]{8}T[0-9]{6}Z", detail.get("stamp", "")))
            if state in ("manifest", "switched"):
                require({"directory", "targetId", "archiveDir", "archiveId", "archiveHash",
                         "fingerprint", "history", "generation"} <= detail.keys())
            slug = detail["slug"]
        else:
            slug = lib._allocate_slug(db, mind["name"])
        require(not db.execute("SELECT 1 FROM mycelia WHERE slug=? AND id!=?", (slug, scope)).fetchone())
    directory = checked_path(lib.mycelium_root / slug)
    target = directory / "store.sqlite3"
    require(layout == ("manifest" if state == "switched" else "legacy"))
    if state == "switched":
        require(lib.store_path(scope) == target)
    stamp = detail.get("stamp") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive = directory / "archive" / f"legacy-{stamp}.sqlite3"
    with connection(source) as db:
        size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
    from storage_platform import capacity
    free = capacity(lib.mycelium_root)
    required = 0 if state == "switched" else size * 2 + 1024 * 1024
    require(not any(item["path"] == str(archive) for item in lib.backup_index()),
            "An archive index entry already claims this migration destination.")
    return {"dryRun": True, "mind": scope, "name": mind["name"], "layout": layout,
            "source": str(source), "target": str(target), "slug": slug, "stamp": stamp,
            "bytes": size, "freeBytes": free, "requiredBytes": required, "sufficient": free >= required,
            "conflict": directory.exists() and state not in ("manifest", "switched"),
            "resuming": bool(journal), "archive": str(archive), "backup": str(lib.backup_root() / scope),
            "writers": list(MIGRATION_WRITERS), "journal": journal}


def snapshot(lib, origin, path, step):
    with checked_database(path).open("xb"):
        pass
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA synchronous=FULL")
        origin.backup(db, pages=16, progress=lambda *_: lib._migration_checkpoint(step))
        require(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete")
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    lib._fsync_directory(path.parent)


def prepare(lib, scope, info, origin, proof, history):
    attempt = uuid4().hex
    stage = lib.mycelium_root / (".migration-" + attempt)
    detail = dict(version=2, attempt=attempt, stamp=info["stamp"], slug=info["slug"],
                  source=info["source"], sourceId=pin(Path(info["source"])), mind=lib.identity(scope),
                  root=pin(lib.mycelium_root), generation=proof, history=history)
    lib._journal_write(scope, "migrate", "copy", detail)
    stage.mkdir(mode=0o700)
    lib._fsync_directory(stage.parent)
    target = stage / "store.sqlite3"
    archive = stage / "archive" / ".pending"
    archive.parent.mkdir(mode=0o700)
    try:
        snapshot(lib, origin, target, "copy")
        snapshot(lib, origin, archive, "archive-copy")
        lib._migration_checkpoint("validate")
        for path in (target, archive):
            with connection(path) as db:
                require(verify(lib, scope, db) == proof)
        detail.update(directory=pin(stage), targetId=pin(target), archiveId=pin(archive),
                      archiveHash=file_digest(archive), archiveDir=pin(archive.parent))
        detail["fingerprint"] = lib._write_manifest(scope, info["slug"], detail["mind"], staging=stage,
            origin={"kind": "migrated", "source": info["source"],
                    "migratedAt": datetime.now(timezone.utc).isoformat()})
        lib._fsync_directory(stage)
    except Exception:
        lib._journal_write(scope, "migrate", "invalid", detail)
        raise
    lib._journal_write(scope, "migrate", "manifest", detail)
    lib._migration_checkpoint("manifest")
    return detail


def evidence(lib, scope, directory, detail):
    lib.require_volume()
    require(pin(directory) == detail["directory"] and pin(directory / "store.sqlite3") == detail["targetId"]
            and pin(directory / "archive") == detail["archiveDir"]
            and file_digest(checked_database(directory / "manifest.json")) == detail["fingerprint"])
    lib._check_private(directory.stat())
    lib._check_private((directory / "archive").stat())
    manifest = lib.read_manifest(directory / "manifest.json")
    require(manifest and manifest["id"] == scope and manifest["identity"] == detail["mind"]
            and manifest["store"]["integrity"] == file_digest(checked_database(directory / "store.sqlite3")),
            "Destination diverged. Writes frozen.")


@contextmanager
def transaction(lib, scope, expected, detail):
    with closing(lib._catalog_db()) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        require(db.execute("SELECT state,detail FROM storage_journal WHERE id=?", ("migrate:" + scope,)).fetchone()
                == (expected, json.dumps(detail, sort_keys=True)))
        active = lib._personal_ai(db)
        require(active and active[0] == scope and lib._identity(db, scope) == detail["mind"])
        require(db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone()
                == (lib._binding(db, scope),))
        yield db


def migrate(lib, scope):
    info = plan(lib, scope)
    require(not info["conflict"], "Migration destination is occupied.")
    source, target, archive = (Path(info[key]) for key in ("source", "target", "archive"))
    directory = target.parent
    journal = info["journal"] or {}
    state, detail = journal.get("state"), journal.get("detail")
    with ExitStack() as locks:
        # A separate RESERVED writer prevents even out-of-band SQLite commits.
        # The backup API must use a reader, never the connection holding the reservation.
        locks.enter_context(connection(source, lock=True))
        origin = locks.enter_context(connection(source))
        proof = verify(lib, scope, origin)
        history = continuity(lib, scope, locks, origin)
        if state in ("manifest", "switched"):
            stage = lib.mycelium_root / (".migration-" + detail["attempt"])
            require(stage.exists() != directory.exists())
            current = stage if stage.exists() else directory
            evidence(lib, scope, current, detail)
            with connection(current / target.name) as db:
                require(verify(lib, scope, db) == detail["generation"], "Destination diverged. Writes frozen.")
            if proof != detail["generation"] or history != detail["history"]:
                require(state == "manifest", "Post-switch divergence. Writes frozen.")
                if current == directory:
                    directory.rename(stage)
                    lib._fsync_directory(directory.parent)
                state = "stale"
        if state not in ("manifest", "switched"):
            require(info["sufficient"], "Insufficient space for both migration snapshots.")
            detail = prepare(lib, scope, info, origin, proof, history)
            stage = lib.mycelium_root / (".migration-" + detail["attempt"])
        if state != "switched" and stage.exists():
            evidence(lib, scope, stage, detail)
            require(not os.path.lexists(directory))
            stage.rename(directory)
            lib._migration_checkpoint("published")
        # A previous process may have died after rename and before the sync.
        lib._fsync_directory(directory.parent)
        evidence(lib, scope, directory, detail)
        destination = locks.enter_context(connection(target, lock=True))
        require(verify(lib, scope, destination) == proof)
        pending = archive.parent / ".pending"
        require(pending.exists() != archive.exists())
        candidate = pending if pending.exists() else archive
        check_archive(lib, scope, candidate, detail)
        if state != "switched":
            require(pin(source) == detail["sourceId"])
            with transaction(lib, scope, "manifest", detail) as catalog:
                catalog.execute("UPDATE mycelia SET layout='manifest', slug=?, manifest_fingerprint=? WHERE id=?",
                                (info["slug"], detail["fingerprint"], scope))
                lib._pin(catalog, scope)
                lib._journal_step(catalog, scope, "migrate", "switched", detail)
                lib._migration_checkpoint("switching")
            lib._migration_checkpoint("switched")
        lib._verifying = scope
        try:
            with lib.open(scope) as store:
                store.db.execute("PRAGMA query_only=ON")
                require(lib.store_path(scope) == target and verify(lib, scope, store.db, store) == proof)
            require(any(m["id"] == scope and m["active"] and m["layout"] == "manifest" for m in lib.minds()))
        finally:
            lib._verifying = None
        lib._migration_checkpoint("archive")
        if candidate == pending:
            require(not os.path.lexists(archive))
            pending.rename(archive)
            lib._migration_checkpoint("renamed")
        lib._fsync_directory(archive.parent)
        check_archive(lib, scope, archive, detail)
        evidence(lib, scope, directory, detail)
        require(pin(source) == detail["sourceId"] and generation(origin) == proof)
        for kind, path in history_paths(lib, scope):
            require(path.exists() == (kind in history))
            if path.exists():
                if kind == "plan":
                    require(file_digest(path) == history[kind])
                else:
                    with connection(path) as db:
                        if kind == "chat":
                            require_receipts_preserved(db, destination, history.get("chat_unresolved", ()))
                        require(generation(db) == history[kind])
        now = datetime.now(timezone.utc).isoformat()
        done = dict(detail, archive=str(archive))
        with transaction(lib, scope, "switched", detail) as catalog:
            catalog.execute("INSERT INTO backup_index VALUES (?,?,?,?,?,?,?)",
                            (scope, str(archive), "migration-archive", now, archive.stat().st_size,
                             now, detail["archiveHash"]))
            lib._migration_checkpoint("index")
            # Durable retirement evidence, in the same transaction as the index
            # row and the done journal row (audit MA-4).
            record_retirement(catalog, scope, done, now)
            lib._journal_step(catalog, scope, "migrate", "done", done)
    return {**info, "dryRun": False, "layout": "manifest", "journal": lib._journal_row(scope, "migrate")}


def check_archive(lib, scope, path, detail):
    require(pin(checked_database(path)) == detail["archiveId"] and file_digest(path) == detail["archiveHash"])
    require(not any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")))
    with connection(path) as db:
        require(verify(lib, scope, db) == detail["generation"])


# --- relocating a manifest mind into a new Mycelium root (contract §3.1) -----
#
# Relocation *copies*: the source directory is never rewritten, renamed or
# deleted, so an interrupted cutover is discarded rather than rolled back and a
# failed one costs nothing but bytes. The copy is staged under the new root,
# verified against the mind's own store, published in place, and then the
# settings root and every mind's binding move together in one catalog
# transaction. Until that transaction commits, every mind still resolves at the
# old root, and a non-done `relocate` journal blocks all writes.

RELOCATION_ROOM = 1024 * 1024


def directory_bytes(directory):
    """The bytes a mind directory occupies, without following any symlink."""
    total = 0
    for base, _directories, files in os.walk(directory):
        for name in files:
            path = Path(base) / name
            if path.is_symlink():
                continue
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def relocation_source(lib, scope):
    """The recorded location, identity and pinned binding of one manifest mind."""
    require(isinstance(scope, str) and ID.fullmatch(scope), "Choose a mind to relocate.")
    with closing(lib._catalog_db()) as db:
        row = db.execute("""SELECT mycelia.layout, mycelia.slug, mycelia.manifest_fingerprint,
                identity_bindings.identity FROM mycelia
            LEFT JOIN identity_bindings ON identity_bindings.scope=mycelia.id WHERE mycelia.id=?""",
            (scope,)).fetchone()
        require(row is not None, "Unknown mind.")
        layout, slug, fingerprint, mind = row
        require(layout == "manifest" and isinstance(slug, str) and re.fullmatch("[a-z0-9-]+", slug)
                and isinstance(fingerprint, str) and isinstance(mind, str) and ID.fullmatch(mind),
                "Only a manifest mind can be relocated.")
        require(lib.mycelium_root != lib.root, "Manifest minds require a separate Mycelium directory.")
        # A completed relocation leaves a `done` row behind; only an interrupted
        # one blocks the next move of the same mind.
        relocation = lib._journal_row(scope, "relocate")
        require(relocation is None or relocation["state"] == "done",
                "An interrupted relocation requires recovery.")
        binding = lib._binding(db, scope)
        require(db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone() == (binding,),
                "The registered store or identity changed. Recovery required.")
        identity = lib._identity(db, scope)
    directory = checked_path(lib.mycelium_root / slug)
    manifest = checked_database(directory / "manifest.json")
    require(file_digest(manifest) == fingerprint, "The manifest does not match the catalog binding.")
    return {"scope": scope, "slug": slug, "identity": identity, "directory": directory,
            "manifestId": pin(manifest), "manifest": fingerprint, "binding": binding}


def relocation_plan(lib, scope, target):
    """Preview relocating one manifest mind into a new root; never writes."""
    target = checked_path(target)
    source = relocation_source(lib, scope)
    require(target != lib.mycelium_root, "Choose a different Mycelium directory.")
    directory = target / source["slug"]
    size = directory_bytes(source["directory"])
    from storage_platform import capacity
    free = capacity(target if target.is_dir() else target.parent)
    required = size + RELOCATION_ROOM
    return {"dryRun": True, "mind": scope, "slug": source["slug"],
            "source": str(source["directory"]), "target": str(directory),
            "bytes": size, "freeBytes": free, "requiredBytes": required, "sufficient": free >= required,
            "conflict": os.path.lexists(directory), "journal": lib._journal_row(scope, "relocate")}


def _copy_store(source, target, checkpoint):
    """A consistent snapshot of the mind's store via the SQLite backup API."""
    with checked_database(target).open("xb"):
        pass
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as origin, \
            closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as copy:
        copy.execute("PRAGMA synchronous=FULL")
        origin.backup(copy, pages=16, progress=lambda *_: checkpoint("relocation-copy"))
        require(copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete",
                "The relocated store copy could not be made durable.")
    with target.open("rb") as handle:
        os.fsync(handle.fileno())


def _copy_verbatim(source, target):
    """Copy one file byte for byte, without following a symlink."""
    require(source.is_file() and not source.is_symlink(), "Unsupported file in the mind directory.")
    shutil.copyfile(source, target, follow_symlinks=False)
    with target.open("rb") as handle:
        os.fsync(handle.fileno())


def copy_mind(source, stage, checkpoint):
    """Copy one mind directory into a fresh staging directory.

    The store is copied through the backup API; the manifest and the archive
    sidecars are copied verbatim, so the copy's manifest keeps the exact
    fingerprint the catalog pinned. Returns the copy's evidence."""
    _copy_store(source / "store.sqlite3", stage / "store.sqlite3", checkpoint)
    _copy_verbatim(source / "manifest.json", stage / "manifest.json")
    archives = {}
    archive = source / "archive"
    if archive.is_dir():
        (stage / "archive").mkdir(mode=0o700)
        for entry in sorted(archive.iterdir()):
            _copy_verbatim(entry, stage / "archive" / entry.name)
            archives[entry.name] = {"pin": pin(stage / "archive" / entry.name),
                                    "hash": file_digest(stage / "archive" / entry.name)}
    return archives


def relocation_evidence(lib, scope, directory, detail):
    """Verify that a copied mind directory is exactly the mind it claims to be."""
    require(directory.is_dir() and not directory.is_symlink())
    lib._check_private(directory.stat())
    manifest = checked_database(directory / "manifest.json")
    require(pin(manifest) == detail["manifestId"] and file_digest(manifest) == detail["manifest"],
            "The relocated manifest diverged. Writes frozen.")
    data = lib.read_manifest(manifest)
    require(data and data["id"] == scope and data["identity"] == detail["identity"],
            "The relocated manifest does not match the mind.")
    store = checked_database(directory / "store.sqlite3")
    require(not any(Path(str(store) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
            "The relocated store carries a write-ahead log. Writes frozen.")
    with connection(store) as db:
        require(verify(lib, scope, db) == detail["store"],
                "The relocated store diverged. Writes frozen.")
    for name, record in detail["archives"].items():
        path = checked_database(directory / "archive" / name)
        require(pin(path) == record["pin"] and file_digest(path) == record["hash"],
                "A relocated archive diverged. Writes frozen.")


def relocate(lib, scope, target):
    """Copy one manifest mind into a verified staging directory under `target`.

    Called while `M` is still the old root: the journal records a copy that
    nothing has been switched to yet, and the source directory is left exactly
    where it is."""
    target = checked_path(target)
    require(target.is_dir(), "The new Mycelium directory is not available.")
    require(target != lib.mycelium_root, "The Mycelium directory is already configured.")
    source = relocation_source(lib, scope)
    directory = target / source["slug"]
    require(not os.path.lexists(directory), "The relocation destination is occupied.")
    size = directory_bytes(source["directory"])
    from storage_platform import capacity
    require(capacity(target) >= size + RELOCATION_ROOM,
            "Insufficient space to relocate the mind into the new Mycelium directory.")
    with connection(source["directory"] / "store.sqlite3") as origin:
        proof = verify(lib, scope, origin)
    attempt = uuid4().hex
    stage = target / (".relocation-" + attempt)
    detail = {"version": 1, "attempt": attempt, "slug": source["slug"], "identity": source["identity"],
              "source": str(source["directory"]), "sourceId": source["manifestId"],
              "sourceBinding": source["binding"], "target": str(target), "directory": str(directory)}
    lib._journal_write(scope, "relocate", "copy", detail)
    try:
        stage.mkdir(mode=0o700)
        lib._fsync_directory(target)
        archives = copy_mind(source["directory"], stage, lib._migration_checkpoint)
        lib._fsync_directory(stage)
        with connection(stage / "store.sqlite3") as db:
            require(verify(lib, scope, db) == proof,
                    "The relocated copy does not match the mind's store.")
        detail.update(stage=pin(stage), store=proof, manifest=file_digest(stage / "manifest.json"),
                      manifestId=pin(stage / "manifest.json"), archives=archives)
        lib._journal_write(scope, "relocate", "ready", detail)
    except Exception:
        lib._journal_write(scope, "relocate", "invalid", detail)
        raise
    lib._migration_checkpoint("relocation-ready")
    return {"dryRun": False, "mind": scope, "slug": source["slug"], "source": str(source["directory"]),
            "target": str(directory), "staged": str(stage), "journal": lib._journal_row(scope, "relocate")}


def relocate_finish(lib, scope, target):
    """Publish a staged relocation: rename the verified copy into place.

    Runs before the root switch, so it touches no catalog row and no binding: a
    crash here leaves every mind resolvable at the old root and the copy
    discardable."""
    target = checked_path(target)
    journal = lib._journal_row(scope, "relocate")
    require(journal is not None and journal["state"] in ("ready", "published"),
            "No staged relocation to publish.")
    detail = journal["detail"]
    require(isinstance(detail, dict) and detail.get("version") == 1 and detail.get("target") == str(target)
            and isinstance(detail.get("attempt"), str) and ID.fullmatch(detail["attempt"])
            and isinstance(detail.get("slug"), str) and re.fullmatch("[a-z0-9-]+", detail["slug"]),
            "Inconsistent relocation evidence. Manual recovery required.")
    directory = checked_path(target / detail["slug"])
    if journal["state"] == "ready":
        stage = checked_path(target / (".relocation-" + detail["attempt"]))
        require(pin(stage) == detail.get("stage"), "The staging directory changed. Retry the relocation.")
        relocation_evidence(lib, scope, stage, detail)
        require(not os.path.lexists(directory), "The relocation destination is occupied.")
        stage.rename(directory)
        lib._fsync_directory(target)
        lib._journal_write(scope, "relocate", "published", detail)
        lib._migration_checkpoint("relocation-published")
    relocation_evidence(lib, scope, directory, detail)
    return {"mind": scope, "directory": str(directory), "journal": lib._journal_row(scope, "relocate")}


def relocation_switch(lib, target, info, scopes):
    """Publish the new root and every relocated binding in one transaction.

    The recorded root, its volume identity and each mind's binding move
    together, so no mind is ever read under the new root before its copy is
    published, and none still records the old root afterwards."""
    target = checked_path(target)
    scopes = list(scopes)
    require(scopes, "No relocation to switch.")
    with closing(lib._catalog_db()) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT id, mind, state, detail FROM storage_journal
                             WHERE operation='relocate' AND state!='done'""").fetchall()
        require(sorted(row[1] for row in rows) == sorted(scopes),
                "Inconsistent relocation evidence. Manual recovery required.")
        bindings = {}
        for _id, scope, state, raw in rows:
            require(state == "published", "A relocation is not published. Recovery required.")
            try:
                detail = json.loads(raw)
            except ValueError:
                detail = None
            require(isinstance(detail, dict) and detail.get("version") == 1 and detail.get("target") == str(target)
                    and isinstance(detail.get("slug"), str) and re.fullmatch("[a-z0-9-]+", detail["slug"]),
                    "Inconsistent relocation evidence. Manual recovery required.")
            identity = detail.get("identity") or {}
            require(isinstance(identity, dict) and isinstance(identity.get("id"), str)
                    and ID.fullmatch(identity["id"]),
                    "Inconsistent relocation evidence. Manual recovery required.")
            directory = checked_path(target / detail["slug"])
            require(lib.read_manifest(directory / "manifest.json") is not None
                    and db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone()
                    == (detail["sourceBinding"],),
                    "The relocated mind does not match its registration.")
            # The binding records the identity's permanent ID, not the manifest's
            # `{id, name}` pair, so the relocated row matches `Library._binding`.
            bindings[scope] = Library._store_binding("manifest", detail["slug"], identity["id"],
                                                     directory, directory / "store.sqlite3")
        db.execute("""INSERT INTO storage_settings (singleton, mycelium_root, volume_dev, volume_ino, updated)
            VALUES (1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET mycelium_root=excluded.mycelium_root,
            volume_dev=excluded.volume_dev, volume_ino=excluded.volume_ino, updated=excluded.updated""",
            (str(target), info.st_dev, info.st_ino, datetime.now(timezone.utc).isoformat()))
        for _id, scope, _state, raw in rows:
            db.execute("INSERT OR REPLACE INTO store_bindings VALUES (?,?)", (scope, bindings[scope]))
            lib._journal_step(db, scope, "relocate", "done", json.loads(raw))
    return {"myceliumRoot": str(target), "relocated": sorted(bindings)}

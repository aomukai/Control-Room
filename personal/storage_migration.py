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
import sqlite3
from uuid import uuid4

from memories import ID, InputError, MIGRATION_WRITERS, checked_database, checked_path, file_digest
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

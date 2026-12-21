"""Version 2 portable mind snapshots. Call only inside Library.operation."""
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tarfile
import zlib
from tempfile import TemporaryDirectory
from uuid import uuid4

from memories import (APP_VERSION, ID, InputError, MANIFEST_KIND, MANIFEST_VERSION, STORE_FORMAT,
                      checked_database, checked_path, clean_name, file_digest)
from storage_platform import check_folder, capacity
from storage_migration import connection, generation, pin, require, snapshot, verify

ROUTINE = ("manual", "scheduled")
CHAT = ("chats", "turns", "chat_kinds", "native_details", "chat_identities", "turn_provenance",
        "outbox", "memory_events", "lifecycle_events", "pending_decisions", "processing_jobs",
        "memory_derivations")
SIMPLE = ("simple_chat_threads", "simple_chat_turns", "simple_chat_summaries",
          "simple_chat_activity", "simple_chat_sources")
HISTORY = {"chat.sqlite3": CHAT, "simple.sqlite3": SIMPLE, "workbench.sqlite3": ("layouts",)}
PLAN = "dream-plan.json"
PLAN_FIELDS = {"scope", "created", "shadow", "verifiedMessages", "messageIssues", "unverified",
               "messageParts", "exactRepeats", "structural", "pairs", "associations",
               "semantic", "cardId", "usage"}
LIMIT = 8 * 1024**3 - 1  # USTAR length field


def directory(lib, path, *, create=False):
    """A previously enrolled directory must never be recreated or silently rebound."""
    checked_path(path)
    check_folder(path if path.exists() else path.parent, backup=True)
    with closing(lib._catalog_db()) as db, db:
        row = db.execute("SELECT dev,ino,marker FROM backup_directories WHERE path=?", (str(path),)).fetchone()
        if not path.exists():
            require(create and not row, "Backup directory unavailable. Reconnect the original volume.")
            path.mkdir(mode=0o700)
            lib._fsync_directory(path.parent)
        require(path.is_dir(), "Expected a backup directory.")
        try:
            lib._check_private(path.stat())
        except ValueError as error:
            raise InputError("Use a private backup folder (0700 or private exFAT mount masks).") from error
        current = tuple(pin(path))
        if row is None and create:
            marker = uuid4().hex
            with (path / (".control-room-backup-" + marker)).open("xb") as out:
                out.write(marker.encode())
                out.flush()
                os.fsync(out.fileno())
            lib._fsync_directory(path)
            db.execute("INSERT INTO backup_directories VALUES (?,?,?,?)", (str(path), *current, marker))
        else:
            require(row and row[:2] == current and ID.fullmatch(row[2]),
                    "Backup directory has changed or is unregistered.")
            marker = checked_database(path / (".control-room-backup-" + row[2]))
            require(marker.is_file() and marker.stat().st_size == 32 and marker.read_bytes() == row[2].encode(),
                    "Missing backup directory marker.")
    return current


def destination(lib, scope, *, create=False):
    require(isinstance(scope, str) and ID.fullmatch(scope), "Invalid backup scope.")
    root = lib.backup_root()
    settings = lib.storage_settings()
    if settings["backupRoot"]:
        require(root.is_dir() and pin(root) == [settings["backupDev"], settings["backupIno"]],
                "The registered backup destination is unavailable.")
        lib._protect(root)
    else:
        lib._check_root()
    if create:
        with closing(lib._catalog_db()) as db:
            previous = db.execute("SELECT path FROM backup_index WHERE kind!='migration-archive'").fetchall()
        for name, in previous:
            if Path(name).parent.parent == root:
                require(root.exists() and (Path(name).parent != root / scope or (root / scope).exists()),
                        "An earlier backup directory is missing.")
    if root.exists() and not settings["backupRoot"]:
        require(root.stat().st_dev == lib.mycelium_root.stat().st_dev)
    dev, _ = directory(lib, root, create=create)
    require(settings["backupRoot"] or dev == lib.mycelium_root.stat().st_dev)
    folder = root / scope
    if folder.exists():
        require(pin(folder)[0] == dev)
    require(directory(lib, folder, create=create)[0] == dev, "Backup folder crosses a volume boundary.")
    return folder


def paths(lib, scope):
    return {"chat.sqlite3": lib.state_path(scope, "chat"),
            "workbench.sqlite3": lib.state_path(scope, "workbench"),
            "simple.sqlite3": checked_database(lib.root / "simple-chat.sqlite3")}


def initialize_history(db, name):
    from conversations import SCHEMA, migrate_conversations
    from simple_chat import SCHEMA as SIMPLE_SCHEMA
    db.row_factory = sqlite3.Row
    if name == "workbench.sqlite3":
        db.execute("CREATE TABLE layouts(identity TEXT PRIMARY KEY, data TEXT NOT NULL, revision INTEGER NOT NULL)")
        return
    db.executescript(SCHEMA if name == "chat.sqlite3" else SIMPLE_SCHEMA)
    if name == "chat.sqlite3":
        migrate_conversations(db)


def schema(db):
    return set(map(tuple, db.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL")))


def project(source, target, name, scope):
    """Build new databases. No free pages, grants, account bindings or settings are copied."""
    initialize_history(target, name)
    tables = {r[0] for r in source.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if name == "workbench.sqlite3":
        require(tables == {"layouts"}, "Unknown legacy Workbench schema.")
    with target:
        for table in HISTORY[name]:
            if table not in tables:
                require(table not in ("chats", "turns", "outbox"), "Incomplete conversation database.")
                continue
            columns = [r[1] for r in source.execute(f"PRAGMA table_info({table})")]
            allowed = {r[1] for r in target.execute(f"PRAGMA table_info({table})")}
            require(set(columns) <= allowed, "Unsupported conversation schema.")
            names = ",".join(columns)
            where = " WHERE scope=?" if name == "simple.sqlite3" else ""
            rows = source.execute(f"SELECT {names} FROM {table}{where} ORDER BY rowid", (scope,) if where else ())
            target.executemany(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' for _ in columns)})", rows)


def check_history(db, name, scope, memory, identity):
    with closing(sqlite3.connect(":memory:")) as model:
        initialize_history(model, name)
        require(schema(db) == schema(model), "Incompatible conversation schema.")
    proof = generation(db)
    for table, count in proof["counts"].items():
        if table not in HISTORY[name] and not table.startswith("sqlite_"):
            require(not count, "Unexpected installation data.")
    if name == "workbench.sqlite3":
        require(not db.execute("SELECT 1 FROM layouts WHERE identity IS NOT ?", (identity["id"],)).fetchone())
        return proof
    for table in SIMPLE if name == "simple.sqlite3" else ("lifecycle_events", "pending_decisions"):
        require(not db.execute(f"SELECT 1 FROM {table} WHERE scope!=?", (scope,)).fetchone())
    if name == "chat.sqlite3":
        require(not db.execute("SELECT 1 FROM chat_identities WHERE identity IS NOT NULL AND identity!=?",
                               (identity["id"],)).fetchone(), "Foreign chat identity.")
        for stored, in db.execute("SELECT snapshot FROM turn_provenance"):
            record = json.loads(stored)
            require(isinstance(record, dict) and record.get("scopeId") == scope, "Foreign chat provenance.")
        require(not db.execute("SELECT 1 FROM turns WHERE state='running'").fetchone()
                and not db.execute("SELECT 1 FROM pending_decisions WHERE state='starting'").fetchone(),
                "Finish active turns before taking a recovery snapshot.")
        for receipt, in db.execute("SELECT receipt FROM outbox WHERE state='sealed'"):
            require(memory.execute("SELECT 1 FROM memories WHERE id=?", (receipt,)).fetchone(),
                    "Unresolved conversation receipt.")
    return proof


def store_proof(lib, scope, db):
    from mycelium import engram
    from memories import PROVENANCE_SCHEMA
    with closing(lib.store_type(":memory:")) as model:
        lib.retrieval.setup(model)
        required = schema(model.db)
        engram.setup(model)
        if lib.associations:
            lib.associations.setup(model)
        model.db.execute(PROVENANCE_SCHEMA)
        require(required <= schema(db) <= schema(model.db), "Unsupported Mycelium schema.")
    return verify(lib, scope, db)


def check_plan(path, scope):
    require(path.stat().st_size <= 1024**2)
    data = json.loads(path.read_text("utf8"), object_pairs_hook=unique)
    require(isinstance(data, dict) and data.get("scope") == scope and data.get("shadow") is True
            and data.keys() <= PLAN_FIELDS, "Unsupported dream plan.")
    return file_digest(path)


def proofs(lib, scope, work, members, identity):
    with connection(work / f"{scope}.sqlite3") as memory:
        result = {"store": store_proof(lib, scope, memory)}
        for name in HISTORY:
            if name in members:
                with connection(work / name) as db:
                    result[name] = check_history(db, name, scope, memory, identity)
        if PLAN in members:
            result[PLAN] = check_plan(work / PLAN, scope)
    return result


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "Duplicate metadata key.")
    return dict(pairs)


def unpack(archive, work, scope):
    """Read bounded USTAR blocks directly. No link, sparse, PAX or path interpretation."""
    require(ID.fullmatch(scope) and 0 < checked_database(archive).stat().st_size <= 6 * LIMIT)
    allowed = {f"{scope}.sqlite3", "manifest.json", "meta.json", PLAN, *HISTORY}
    members = set()
    with gzip.open(archive, "rb") as stream:
        while True:
            block = stream.read(512)
            if block == bytes(512):
                tail = stream.read(10241)
                require(512 <= len(tail) <= 10240 and not any(tail) and len(tail) % 512 == 0)
                break
            info = tarfile.TarInfo.frombuf(block, "utf8", "strict")
            name = info.name
            require(name in allowed and name not in members and info.type == tarfile.REGTYPE
                    and block[:100] == name.encode().ljust(100, b"\0") and not info.linkname
                    and 0 < info.size <= (1024**2 if name.endswith(".json") else LIMIT),
                    "Unexpected or malformed backup member.")
            members.add(name)
            with (work / name).open("xb") as out:
                remaining = info.size
                while remaining:
                    data = stream.read(min(remaining, 1024**2))
                    require(data, "Truncated archive.")
                    out.write(data)
                    remaining -= len(data)
            require(stream.read(-info.size % 512) == bytes(-info.size % 512))
    return members


def validate(lib, scope, archive, work, digest, mind=None):
    require(file_digest(checked_database(archive)) == digest, "Archive checksum mismatch.")
    try:
        members = unpack(archive, work, scope)
        member = f"{scope}.sqlite3"
        require({member, "meta.json", "manifest.json"} <= members)
        meta, manifest = [json.loads((work / name).read_text("utf8"), object_pairs_hook=unique)
                          for name in ("meta.json", "manifest.json")]
        require(set(meta) == {"id", "identity", "name", "format", "version", "created", "bytes",
                              "counts", "completeness", "appVersion", "sha256", "proof", "kind"}
                and meta["kind"] in (*ROUTINE, "pre-restore")
                and datetime.fromisoformat(meta["created"]).tzinfo is not None
                and set(manifest) == {"id", "identity", "kind", "version", "created", "store"}
                and manifest["created"] == meta["created"])
        identity = meta["identity"]
        hashes = {name: file_digest(work / name) for name in members - {"meta.json"}}
        size = (work / member).stat().st_size
        require(meta["sha256"] == hashes and meta["id"] == manifest["id"] == scope
                and meta["version"] == 2 and meta["format"] == STORE_FORMAT and meta["bytes"] == size
                and meta["completeness"] == "complete" and manifest["kind"] == MANIFEST_KIND
                and manifest["version"] == MANIFEST_VERSION and identity == manifest["identity"]
                and set(identity) == {"id", "name"} and ID.fullmatch(identity["id"])
                and clean_name(identity["name"]) == meta["name"] == identity["name"]
                and (mind is None or mind["id"] == identity["id"])
                and manifest["store"] == {"engine": "sqlite", "format": STORE_FORMAT, "path": member,
                                          "integrity": hashes[member], "bytes": size}, "Invalid archive identity or format.")
        proof = proofs(lib, scope, work, members, identity)
        require(proof == meta["proof"] and meta["counts"] == counts(proof), "Recovery proof mismatch.")
        require(file_digest(checked_database(archive)) == digest)
        return meta
    except (EOFError, zlib.error, gzip.BadGzipFile, tarfile.TarError, tarfile.HeaderError, KeyError, TypeError,
            sqlite3.DatabaseError, UnicodeError, ValueError) as error:
        raise InputError(f"Invalid recovery archive: {error}") from error


def counts(proof):
    return {key: proof["store"]["counts"][key] for key in ("memories", "links")}


def publish(lib, scope, kind, *, before=None):
    require(kind in (*ROUTINE, "pre-restore"))
    lib.require_volume(scope)
    identity = lib._identity_row(scope)
    require(identity, "No permanent identity.")
    folder = destination(lib, scope, create=True)
    require(folder.stat().st_mode & 0o222 and os.access(folder, os.W_OK), "Read-only backup destination.")
    now = datetime.now(timezone.utc)
    final = folder / f"mycelium-{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex}.tar.gz"
    partial = final.with_suffix(".gz.partial")
    member = f"{scope}.sqlite3"
    with ExitStack() as stack:
        files = {member: lib.store_path(scope), **paths(lib, scope)}
        locked = {n: stack.enter_context(connection(p, lock=True)) for n, p in files.items() if p.exists()}
        require(member in locked)
        for name, db in locked.items():
            if name != member:
                require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Damaged history database.")
        if before is not None:
            before.update({n: [pin(files[n]), generation(db)] for n, db in locked.items()})
        sizes = sum(db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
                    for db in locked.values())
        require(capacity(folder) >= sizes + sizes // 50 + 2097152, "Insufficient backup space.")
        require(capacity(lib.root) >= 2 * sizes + 2097152, "Insufficient staging space.")
        work = Path(stack.enter_context(TemporaryDirectory(dir=lib.root, prefix=".build-")))
        expected = {"store": store_proof(lib, scope, locked[member])}
        with connection(files[member]) as reader:
            snapshot(lib, reader, work / member, "backup-copy")
        for name in HISTORY.keys() & locked.keys():
            with closing(sqlite3.connect(work / name)) as db:
                project(locked[name], db, name, scope)
                expected[name] = check_history(db, name, scope, locked[member], identity)
        portable = list(locked)
        plan = lib.state_path(scope, "plan")
        if plan.exists():
            expected[PLAN] = check_plan(plan, scope)
            shutil.copyfile(plan, work / PLAN)
            portable.append(PLAN)
        manifest = dict(kind=MANIFEST_KIND, version=MANIFEST_VERSION, id=scope,
                        identity=identity, created=now.isoformat(),
                        store=dict(engine="sqlite", path=member, format=STORE_FORMAT,
                                   bytes=(work / member).stat().st_size, integrity=file_digest(work / member)))
        (work / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
        hashes = {name: file_digest(work / name) for name in (*portable, "manifest.json")}
        meta = dict(id=scope, identity=identity, name=identity["name"], format=STORE_FORMAT, version=2,
                    created=now.isoformat(), bytes=(work / member).stat().st_size, counts=counts(expected),
                    completeness="complete", appVersion=APP_VERSION, sha256=hashes, proof=expected, kind=kind)
        (work / "meta.json").write_text(json.dumps(meta), encoding="utf8")
        destination(lib, scope)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(partial, flags, 0o600), "wb") as out:
            with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.USTAR_FORMAT) as tar:
                for name in (*hashes, "meta.json"):
                    tar.add(work / name, arcname=name)
            out.flush()
            os.fsync(out.fileno())
        lib._backup_checkpoint("partial")
        destination(lib, scope)
        digest = file_digest(checked_database(partial))
        with TemporaryDirectory(dir=lib.root, prefix=".verify-") as check:
            require(validate(lib, scope, partial, Path(check), digest, identity) == meta)
        lib.require_volume(scope)
        destination(lib, scope)
        require((file_digest(plan) if plan.exists() else None) == expected.get(PLAN))
        require(not os.path.lexists(final) and file_digest(checked_database(partial)) == digest)
        partial.rename(final)
        lib._backup_checkpoint("published")
        destination(lib, scope)
        lib._fsync_directory(folder)
        destination(lib, scope)
        require(file_digest(checked_database(final)) == digest)
        row = dict(mind=scope, path=str(final), kind=kind, created=now.isoformat(),
                   bytes=final.stat().st_size, verified=datetime.now(timezone.utc).isoformat(), sha256=digest)
        with closing(lib._catalog_db()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("INSERT INTO backup_index VALUES (?,?,?,?,?,?,?)", tuple(row.values()))
            if kind in ROUTINE:
                db.execute("UPDATE backup_attempt SET state='published' WHERE mind=?", (scope,))
            lib._backup_checkpoint("indexed")
    return row


def indexed(lib, scope, archive):
    path = checked_database(Path(archive))
    require(path.parent == destination(lib, scope) and re.fullmatch(
        r"mycelium-\d{8}T\d{6}Z-[a-f0-9]{32}\.tar\.gz", path.name), "Unrecognized archive location.")
    row = next((r for r in lib.backup_index(scope) if r["path"] == str(path)), None)
    require(row and row["kind"] in (*ROUTINE, "pre-restore") and row["verified"]
            and path.stat().st_size == row["bytes"], "Unavailable backup.")
    return row


def preview(lib, scope, archive, digest=None):
    require(isinstance(scope, str) and ID.fullmatch(scope))
    mind = lib._identity_row(scope)
    if mind:
        row = indexed(lib, scope, archive)
        require(digest is None or digest == row["sha256"])
        digest = row["sha256"]
    require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest), "Supply a trusted SHA-256.")
    with TemporaryDirectory(dir=lib.root) as work:
        meta = validate(lib, scope, Path(archive), Path(work), digest, mind)
        if mind:
            require(meta["kind"] == row["kind"] and meta["created"] == row["created"])
        return {**meta, "archiveDigest": digest}


def prune(lib, scope):
    lib.require_volume(scope)
    keep = lib.backup_policy()["retention"]
    valid, removed = [], []
    for row in reversed(lib.backup_index(scope)):
        if row["kind"] not in ROUTINE:
            continue
        try:
            preview(lib, scope, row["path"])
        except (ValueError, OSError, sqlite3.Error):
            continue
        if len(valid) < keep:
            valid.append(row)
            continue
        for candidate in (*valid, row):
            require(indexed(lib, scope, candidate["path"]) == candidate
                    and file_digest(Path(candidate["path"])) == candidate["sha256"])
        path = Path(row["path"])
        destination(lib, scope)
        path.unlink()
        lib._fsync_directory(path.parent)
        with closing(lib._catalog_db()) as db, db:
            db.execute("DELETE FROM backup_index WHERE mind=? AND path=?", (scope, str(path)))
        removed.append(str(path))
    return removed


def status(lib, *, registered=None):
    policy = lib.backup_policy()
    minds = []
    policy.update(available=True, verified=False, error=None)
    try:
        root = lib.backup_root()
        if not policy["external"]:
            lib._check_root()
        with closing(lib._catalog_db()) as db:
            enrolled = db.execute("SELECT 1 FROM backup_directories WHERE path=?", (str(root),)).fetchone()
        if enrolled:
            directory(lib, root)
            policy["verified"] = True
        elif policy["external"] or root.exists():
            raise InputError("Backup destination has no ownership record.")
        else:
            check_folder(root.parent, backup=True)
    except (ValueError, OSError) as error:
        policy.update(available=False, error=str(error))
    with closing(lib._catalog_db()) as db:
        attempts = {scope: dict(kind=kind, started=started, state=state)
                    for scope, kind, started, state in db.execute("SELECT mind,kind,started,state FROM backup_attempt")}
    for mind in registered if registered is not None else lib.storage_minds():
        scope = mind["id"]
        rows = []
        for row in lib.backup_index(scope):
            if row["kind"] == "migration-archive":
                continue
            try:
                indexed(lib, scope, row["path"])
                row["available"] = file_digest(Path(row["path"])) == row["sha256"]
            except (ValueError, OSError):
                row["available"] = False
            rows.append(row)
        error_message = policy["error"]
        try:
            if policy["available"] and any(Path(r["path"]).parent.parent == Path(policy["root"]) for r in rows):
                destination(lib, scope)
        except (ValueError, OSError) as error:
            error_message = str(error)
        good = [r for r in rows if r["kind"] in ROUTINE and r["available"]]
        minds.append(dict(mind, lastAttempt=attempts.get(scope), destinationError=error_message,
                          destination=str(Path(policy["root"]) / scope), archives=rows,
                          verified=len(good), lastBackup=good[-1]["created"] if good else None))
    return dict(policy=policy, minds=minds, manualOnly=True)

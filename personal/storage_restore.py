"""Offline, roll-forward restore. The journal fences all readers between SQLite commits."""
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from memories import ID, checked_database, file_digest, name_key
from storage_backup import (HISTORY, PLAN, SIMPLE, initialize_history, paths, preview, publish,
                            store_proof, validate)
from storage_migration import check_retired, connection, generation, pin, require, snapshot


def files(lib, scope, fresh):
    memory = lib.root / f"{scope}.sqlite3" if fresh else lib.store_path(scope)
    return {f"{scope}.sqlite3": checked_database(memory), **paths(lib, scope)}


def absent(path):
    checked_database(path)
    return not any(os.path.lexists(str(path) + suffix) for suffix in ("", "-wal", "-journal", "-shm"))


def sync(lib, path):
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    lib._fsync_directory(path.parent)


def binding(lib, db, scope):
    require(lib._personal_ai(db) and lib._personal_ai(db)[0] == scope)
    check_retired(lib, db, scope)
    value = lib._binding(db, scope)
    require(db.execute("SELECT binding FROM store_bindings WHERE scope=?", (scope,)).fetchone() == (value,))
    return value


def empty(db):
    return not any(db.execute(f"SELECT 1 FROM {table}").fetchone()
                   for table in ("mycelia", "personal_ai", "identities", "identity_bindings", "store_bindings"))


def blend_simple(old, target, scope):
    """Only replace this mind's rows in the installation-wide simple-chat DB."""
    with closing(sqlite3.connect(old)) as db:
        initialize_history(db, "simple.sqlite3")
        db.execute("ATTACH DATABASE ? AS recovered", (str(target),))
        with db:
            for table in SIMPLE:
                db.execute(f"DELETE FROM main.{table} WHERE scope=?", (scope,))
                db.execute(f"INSERT INTO main.{table} SELECT * FROM recovered.{table} WHERE scope=?", (scope,))
            for table in ("simple_chat_memory_consent", "simple_chat_plan_bindings"):
                db.execute(f"DELETE FROM main.{table} WHERE scope=?", (scope,))


def check_step(db, scope, state, detail):
    rows = db.execute("""SELECT id,mind,operation,state,detail FROM storage_journal
                       WHERE id=? OR (mind=? AND operation='restore')""", ("restore:" + scope, scope)).fetchall()
    require(rows == [("restore:" + scope, scope, "restore", state, json.dumps(detail, sort_keys=True))],
            "The restore journal changed. Manual reconciliation required.")


def prepare(lib, scope, archive, digest):
    with closing(lib._catalog_db()) as db:
        require(not db.execute("SELECT 1 FROM storage_journal WHERE state!='done'").fetchone())
        fresh = empty(db)
        if not fresh:
            lib.require_personal(scope)
            lib.require_volume(scope)
            original = binding(lib, db, scope)
    if fresh:
        require(lib.root == lib.mycelium_root and not lib.attachments,
                "Use a new, empty installation with the default layout for portable recovery.")
    meta = preview(lib, scope, archive, digest)
    identity = meta["identity"] if fresh else lib.identity(scope)
    token = uuid4().hex
    stage = lib.root / (".restore-" + token)
    stage.mkdir(mode=0o700)
    lib._fsync_directory(lib.root)
    validate(lib, scope, Path(archive), stage, meta["archiveDigest"], identity)
    live = files(lib, scope, fresh)
    before = {}
    safety = None
    if not fresh:
        safety = publish(lib, scope, "pre-restore", before=before)
        preview(lib, scope, safety["path"], safety["sha256"])
    plan = lib.state_path(scope, "plan")
    old_plan = None
    if plan.exists():
        require(not fresh)
        old_plan = file_digest(plan)
        require(preview(lib, scope, safety["path"])["proof"].get(PLAN) == old_plan)
    after = {}
    for name, path in live.items():
        target = stage / name
        if name not in before:
            require(absent(path), "Conflicting recovery target.")
            if not target.exists():
                continue
        else:
            private = stage / ("original-" + name)
            with connection(path) as reader:
                snapshot(lib, reader, private, "safety-copy")
            with connection(private) as db:
                require(generation(db) == before[name][1])
            if not target.exists():
                require(name in HISTORY)
                with closing(sqlite3.connect(target)) as db:
                    initialize_history(db, name)
            if name == "simple.sqlite3":
                merged = stage / "scoped.sqlite3"
                with connection(private) as db:
                    snapshot(lib, db, merged, "simple-copy")
                blend_simple(merged, target, scope)
                os.replace(merged, target)
        sync(lib, target)
        with connection(target) as db:
            after[name] = [pin(target), generation(db), file_digest(target)]
    if PLAN in meta["proof"]:
        sync(lib, stage / PLAN)
    detail = dict(version=1, token=token, fresh=fresh, scope=scope, identity=identity, stage=pin(stage),
                  oldPlan=old_plan, newPlan=meta["proof"].get(PLAN),
                  binding=None if fresh else original, before=before, after=after, safety=safety,
                  archive=str(archive), digest=meta["archiveDigest"], counts=meta["counts"])
    lib._journal_write(scope, "restore", "prepared", detail)
    lib._backup_checkpoint("prepared")
    return detail


def reserve(stack, path):
    # Keep SQLite's own exclusive lock between comparison and the backup API's
    # write transaction. Closing the connection releases it, also on process death.
    db = stack.enter_context(closing(sqlite3.connect(checked_database(path).as_uri() + "?mode=rw", uri=True)))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA locking_mode=EXCLUSIVE")
    db.execute("BEGIN EXCLUSIVE")
    db.commit()
    return db


def install_plan(lib, scope, detail, stage):
    path = lib.state_path(scope, "plan")
    current = file_digest(path) if path.exists() else None
    old, new = detail["oldPlan"], detail["newPlan"]
    retired = stage / "original-plan.json"
    if current != new:
        if current:
            require(current == old and not os.path.lexists(retired))
            path.rename(retired)
            lib._fsync_directory(stage)
            lib._fsync_directory(lib.root)
        if old:
            require(file_digest(checked_database(retired)) == old)
        if new:
            require(file_digest(checked_database(stage / PLAN)) == new and not os.path.lexists(path))
            (stage / PLAN).rename(path)
    lib._fsync_directory(lib.root)
    lib._fsync_directory(stage)


def install(lib, scope, detail, stage, live):
    before, after = detail["before"], detail["after"]
    require(set(before) <= set(after) <= set(live) and f"{scope}.sqlite3" in after)
    with ExitStack() as stack:
        pending = []
        for name, path in live.items():
            if name not in after:
                require(absent(path))
                continue
            staged_id, proof, digest = after[name]
            staged = checked_database(stage / name)
            if name not in before:
                if not staged.exists():
                    require(pin(path) == staged_id)
                    require(generation(reserve(stack, path)) == proof)
                    continue
                require(absent(path))
                writer = None
            else:
                old_id, old_proof = before[name]
                require(pin(path) == old_id)
                with connection(stage / ("original-" + name)) as preserved:
                    require(generation(preserved) == old_proof)
                writer = reserve(stack, path)
                current = generation(writer)
                if current == proof:
                    continue
                require(current == old_proof, "Live data diverged during restore. Writes frozen.")
            require(pin(staged) == staged_id and file_digest(staged) == digest)
            with connection(staged) as staged_db:
                require(generation(staged_db) == proof)
            pending.append((name, path, staged, writer))
        for name, path, staged, writer in pending:
            if writer is None:
                require(absent(path))
                staged.rename(path)
                lib._fsync_directory(stage)
            else:
                with connection(staged) as source:
                    source.backup(writer, pages=16, progress=lambda *_: lib._backup_checkpoint("applying"))
                require(generation(writer) == after[name][1])
            lib._fsync_directory(path.parent)
            lib._backup_checkpoint("installed-" + ("history" if name in HISTORY else "store"))
        install_plan(lib, scope, detail, stage)
        with closing(lib._catalog_db()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            check_step(db, scope, "prepared", detail)
            if detail["fresh"]:
                require(empty(db))
                mind = detail["identity"]
                db.execute("INSERT INTO mycelia(id,name,normalized_name) VALUES (?,?,?)",
                           (scope, mind["name"], name_key(mind["name"])))
                db.execute("INSERT INTO identities VALUES (?,?)", (mind["id"], mind["name"]))
                db.execute("INSERT INTO identity_bindings VALUES (?,?)", (scope, mind["id"]))
                db.execute("INSERT INTO personal_ai VALUES (1,?,NULL)", (scope,))
                lib._pin(db, scope)
            else:
                require(binding(lib, db, scope) == detail["binding"])
            lib._journal_step(db, scope, "restore", "switched", detail)
            lib._backup_checkpoint("registry")
    lib._backup_checkpoint("restore-switched")


def restore(lib, scope, archive, digest):
    require(isinstance(scope, str) and ID.fullmatch(scope) and Path(archive).is_absolute())
    journal = lib._journal_row(scope, "restore")
    with closing(lib._catalog_db()) as db:
        if journal:
            check_step(db, scope, journal["state"], journal["detail"])
        else:
            require(not db.execute("SELECT 1 FROM storage_journal WHERE id=?", ("restore:" + scope,)).fetchone())
    if not journal or journal["state"] == "done":
        detail = prepare(lib, scope, archive, digest)
        state = "prepared"
    else:
        state, detail = journal["state"], journal["detail"]
        require(state in ("prepared", "switched") and journal["id"] == "restore:" + scope
                and isinstance(detail, dict) and detail.get("version") == 1 and detail.get("scope") == scope
                and detail["archive"] == str(archive) and ID.fullmatch(detail["token"])
                and (digest is None or digest == detail["digest"]))
    stage = lib.root / (".restore-" + detail["token"])
    require(pin(stage) == detail["stage"])
    with closing(lib._catalog_db()) as db:
        require(not db.execute("SELECT 1 FROM storage_journal WHERE state!='done' AND id!=?",
                               ("restore:" + scope,)).fetchone())
        check_step(db, scope, state, detail)
        if detail["fresh"] and state == "prepared":
            require(empty(db) and lib.root == lib.mycelium_root)
        else:
            current = binding(lib, db, scope)
            require(lib.identity(scope) == detail["identity"] and (detail["fresh"] or current == detail["binding"]))
    live = files(lib, scope, detail["fresh"])
    if state == "prepared":
        install(lib, scope, detail, stage, live)
    lib._verifying = scope
    try:
        with lib.open(scope) as store:
            store.db.execute("PRAGMA query_only=ON")
            require(store_proof(lib, scope, store.db) == detail["after"][f"{scope}.sqlite3"][1])
    finally:
        lib._verifying = None
    plan = lib.state_path(scope, "plan")
    require((file_digest(plan) if plan.exists() else None) == detail["newPlan"])
    with ExitStack() as locks:
        for name, path in live.items():
            if name in detail["after"]:
                db = locks.enter_context(connection(path, lock=True))
                require(pin(path) == detail["before"].get(name, detail["after"][name])[0]
                        and generation(db) == detail["after"][name][1], "Restored state diverged. Writes frozen.")
            else:
                require(absent(path))
        with closing(lib._catalog_db()) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            check_step(db, scope, "switched", detail)
            binding(lib, db, scope)
            require(lib._identity(db, scope) == detail["identity"])
            lib._journal_step(db, scope, "restore", "done", detail)
            lib._backup_checkpoint("restore-done")
    return {"mind": scope, "identity": detail["identity"], "counts": detail["counts"], "safety": detail["safety"]}

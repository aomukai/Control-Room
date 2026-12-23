"""Durable record of the running, or last, orchestrated storage operation.

One singleton catalog row carries what the Control Room frontend polls while an
operator-driven operation (a cutover, a migration, a restore) runs, including
the stretch of it during which the host itself is stopped and no live process
can answer. Each function takes an already-open catalog connection and leaves
the transaction to its caller, so the record is written in the same transaction
as the work it describes and survives a restart without it.

`state` and `error` on `step` describe that one step; `restart` on `step` and
`finish` describes the operation as a whole, which is what survives a crash.
"""
import json
import sqlite3
from datetime import datetime, timezone

from memories import InputError

TABLE = """CREATE TABLE IF NOT EXISTS storage_operation (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    operation TEXT, scope TEXT, target TEXT, state TEXT NOT NULL,
    steps TEXT NOT NULL, restart TEXT, error TEXT,
    started TEXT NOT NULL, updated TEXT NOT NULL)"""

RECORD = ("SELECT operation,scope,target,state,steps,restart,error,started,updated "
          "FROM storage_operation WHERE singleton=1")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _parsed(raw, fallback):
    """A JSON column parsed, or its raw text when the stored value is corrupt."""
    if raw is None:
        return fallback
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _steps(raw):
    """The step list, tolerating a corrupt or non-list value as an empty one."""
    parsed = _parsed(raw, [])
    return parsed if isinstance(parsed, list) else []


def _stored_steps(raw):
    """The step list as read back: a corrupt value keeps its raw text, a
    well-formed non-list reads as empty."""
    parsed = _parsed(raw, [])
    if isinstance(parsed, list):
        return parsed
    return raw if isinstance(parsed, str) else []


def ensure(db):
    """Create the operation record table when it is absent."""
    db.execute(TABLE)


def begin(db, operation, *, scope=None, target=None, steps=()):
    """Replace the singleton record with a freshly started operation."""
    ensure(db)
    now = _now()
    db.execute("INSERT OR REPLACE INTO storage_operation "
               "(singleton,operation,scope,target,state,steps,restart,error,started,updated) "
               "VALUES (1,?,?,?,'running',?,NULL,NULL,?,?)",
               (operation, scope, target, json.dumps([{"name": name, "at": now} for name in steps]), now, now))


def step(db, name, *, state=None, error=None, restart=None):
    """Append one step to the running operation, recording its outcome."""
    ensure(db)
    row = db.execute("SELECT steps FROM storage_operation WHERE singleton=1").fetchone()
    if row is None:
        raise InputError("No storage operation is in progress.")
    entry = {"name": name, "at": _now()}
    if state is not None:
        entry["state"] = state
    if error is not None:
        entry["error"] = error
    steps = _steps(row[0])
    steps.append(entry)
    db.execute("UPDATE storage_operation SET steps=?,updated=?,restart=COALESCE(?,restart) WHERE singleton=?",
               (json.dumps(steps), _now(), None if restart is None else json.dumps(restart), 1))


def finish(db, *, state="done", error=None, restart=None):
    """Record the terminal state of the operation and where it may be resumed."""
    ensure(db)
    db.execute("UPDATE storage_operation SET state=?,error=?,restart=?,updated=? WHERE singleton=?",
               (state, error, None if restart is None else json.dumps(restart), _now(), 1))


def status(db):
    """The current or last operation, or None when there is none.

    A malformed `steps` or `restart` is returned as its raw text, and a table or
    row that cannot be read reports no operation rather than failing the poll.
    """
    try:
        ensure(db)
        row = db.execute(RECORD).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    operation, scope, target, state, steps, restart, error, started, updated = row
    return {"operation": operation, "scope": scope, "target": target, "state": state,
            "steps": _stored_steps(steps), "restart": _parsed(restart, None), "error": error,
            "started": started, "updated": updated}


def clear(db):
    """Forget the singleton record."""
    ensure(db)
    db.execute("DELETE FROM storage_operation WHERE singleton=1")

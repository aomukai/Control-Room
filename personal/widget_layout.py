"""Scoped private persistence for the Workbench's editable widget registry."""

from contextlib import closing
import json
import math
import os
import re
import sqlite3
import sys

from memories import InputError, checked_database

ROUTE = re.compile(r"/api/mycelia/([a-f0-9]{32})/widget-layout")
WIDGET_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SIZES = {"small", "medium", "large"}
EMPTY = {"version": 2, "widgets": []}


def widget_layout(value):
    if not isinstance(value, dict) or value.keys() - {"version", "widgets", "workspaceId"}:
        raise InputError("Invalid widget layout.")
    version, widgets = value.get("version", 1), value.get("widgets")
    if type(version) is not int or version not in (1, 2) or not isinstance(widgets, list) or len(widgets) > 250:
        raise InputError("Invalid widget layout format.")
    used_ids = set()
    for widget in widgets:
        if not isinstance(widget, dict):
            raise InputError("Invalid widget instance.")
        instance, kind = widget.get("instanceId"), widget.get("widgetId")
        if not all(isinstance(key, str) and WIDGET_ID.fullmatch(key) for key in (instance, kind)):
            raise InputError("Invalid widget identifier.")
        if instance in used_ids or not isinstance(widget.get("settings", {}), dict):
            raise InputError("Invalid widget settings.")
        used_ids.add(instance)
        if "position" in widget and "x" not in widget:
            position = widget["position"]
            size = widget.get("size", "small")
            if type(position) is not int or not 0 <= position <= 2500 or not isinstance(size, str) or size not in SIZES:
                raise InputError("Invalid legacy widget position.")
        else:
            for field in ("x", "y", "width", "height"):
                number = widget.get(field)
                lower = 1 if field in ("width", "height") else 0
                if type(number) not in (int, float) or not lower <= number <= 200_000 or not math.isfinite(number):
                    raise InputError("Invalid widget position or size.")
    return {"version": version, "widgets": widgets}


def _path(library, scope, identity):
    active = library.personal_ai()
    if (not active or scope != active["id"] or not active.get("identity")
            or identity != active["identity"]["id"]):
        raise KeyError(scope)
    return checked_database(library.root / f"workbench-{scope}.sqlite3")


def read_layout(library, scope, identity):
    path = _path(library, scope, identity)
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            exists = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='layouts'").fetchone()
            if exists:
                row = db.execute("SELECT data, revision FROM layouts WHERE identity=?", (identity,)).fetchone()
                if row:
                    return {"layout": widget_layout(json.loads(row[0])), "revision": row[1]}
    return {"layout": EMPTY, "revision": 0}


def save_layout(library, scope, identity, layout, revision):
    if type(revision) is not int or revision < 0:
        raise InputError("Reload the Workbench widget layout before saving.")
    layout = widget_layout(layout)
    try:
        serialized = json.dumps(layout, ensure_ascii=False, allow_nan=False)
        serialized.encode("utf-8")
    except (ValueError, RecursionError):
        raise InputError("Invalid widget settings.") from None

    path = _path(library, scope, identity)
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if sys.platform != "win32":
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    with closing(sqlite3.connect(checked_database(path))) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS layouts(identity TEXT PRIMARY KEY, data TEXT NOT NULL, revision INTEGER NOT NULL)")
        row = db.execute("SELECT revision FROM layouts WHERE identity=?", (identity,)).fetchone()
        if revision != (row[0] if row else 0):
            raise FileExistsError("The widget layout changed in another tab.")
        db.execute("INSERT OR REPLACE INTO layouts VALUES (?,?,?)", (identity, serialized, revision + 1))
    return {"revision": revision + 1}


def route(handler, path):
    match = ROUTE.fullmatch(path)
    if not match:
        return False
    scope = match[1]
    library = handler.server.library
    mind = library.personal_ai()
    if not mind or mind["id"] != scope or not mind.get("identity"):
        raise KeyError(scope)
    identity = mind["identity"]["id"]
    if handler.command == "GET":
        handler.json(200, read_layout(library, scope, identity))
    elif handler.command == "PUT":
        body = handler.body(("layout", "revision"))
        handler.json(200, save_layout(library, scope, identity, body["layout"], body["revision"]))
    else:
        raise KeyError(path)
    return True

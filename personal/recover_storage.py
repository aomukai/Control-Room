#!/usr/bin/env python3
"""Offline recovery for Control Room Mycelium storage (Phase 9A, audit MA-2).

Use this only with the host *stopped*.  The tool takes the installation's
exclusive lease (the same OS lock the host takes) and refuses every command
while a host holds it.  It only acts on the data root registered in the
installation's own catalog: a copied or moved catalog is refused instead of
being opened as a second, empty installation.

No HTTP route reaches this tool, and none is added.  The host's production
gates stay closed: there is no migration, restore, prune, runtime cleanup or
backup trigger here.  The only state changes are the two operations the
library already supports for an interrupted migration:

    status [--json]             Read-only inventory.  Opens the catalog and
                                every evidence file with read-only handles;
                                the only thing it may create is the lease file
                                if the installation somehow has none.
    recover SCOPE               Resume the interrupted migration: finish a
                                copy-phase attempt, publish a manifest, or
                                complete the catalog switch.  A done journal
                                and an unknown state are refused with the
                                evidence that is missing.
    abandon SCOPE --confirm SCOPE
                                Discard one copy-phase or invalid attempt and
                                its staging directory.  Requires the exact
                                scope.  A published or switched migration is
                                refused; so is a completed one.
    discard SCOPE --confirm SCOPE
                                Alias for abandon (the library's copy/invalid
                                discard path, never a conversation discard).
    restore-source SCOPE        Reports the evidence and refuses: the library
                                has no supported offline "put the legacy file
                                back" operation.  Restore a portable archive
                                with the normal restore path instead.

Preconditions:
  * the host process for this installation is stopped;
  * --data-root (or CONTROL_ROOM_DATA_ROOT, or the XDG default) names the
    registered root that contains control-room.sqlite3;
  * CONTROL_ROOM_MYCELIUM_SOURCE / --mycelium-source names the native
    Mycelium source checkout this installation already uses.

Limits: this is not a general repair tool.  It does not edit SQLite pages or
journal rows by hand, does not adopt foreign catalogs, does not recreate a
missing store, and does not override the library's evidence checks.  A moved
migration state, contradictory archive/source evidence, or an unknown layout
stays refused with the evidence printed; manual review is then required.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

from memories import CATALOG_ID, InputError, Library, file_digest
from storage_authority import acquire, identity
from storage_migration import retired_detail

SCHEMA = 1


class Refusal(Exception):
    """A precondition failed; nothing was changed."""


def default_root():
    if os.environ.get("CONTROL_ROOM_DATA_ROOT"):
        return Path(os.environ["CONTROL_ROOM_DATA_ROOT"])
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    return base / "control-room" / "personal"


def source_root(arguments):
    return Path(arguments.mycelium_source).expanduser().resolve()


def data_root(arguments):
    path = Path(arguments.data_root).expanduser()
    try:
        root = path.resolve(strict=True)
    except OSError:
        raise Refusal(f"The data root '{path}' is not a usable Control Room directory. "
                      "Pass the registered root that contains control-room.sqlite3.") from None
    if not root.is_dir():
        raise Refusal(f"The data root '{root}' is not a usable Control Room directory.")
    return root


def verified_catalog(root):
    """Prove, read-only, that this catalog is registered for exactly this root.

    A copied directory carries the original installation's ``(st_dev, st_ino)``
    pair, so it is refused before any recovery command could treat it as a new
    installation (and before a lease file could be created there)."""
    catalog = root / "control-room.sqlite3"
    if not catalog.is_file():
        raise Refusal(f"No Control Room catalog at '{catalog}'. Choose the registered data root.")
    try:
        with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] != CATALOG_ID:
                raise Refusal(f"'{catalog}' is not a Control Room catalog.")
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='installation'").fetchone()
            row = db.execute("SELECT token,location FROM installation WHERE singleton=1").fetchone() if table else None
            version = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='app_schema'").fetchone():
                found = db.execute("SELECT version FROM app_schema").fetchone()
                version = found[0] if found else None
    except sqlite3.DatabaseError as error:
        raise Refusal(f"The catalog could not be read without changing it: {error}") from None
    expected = json.dumps([identity(root), identity(catalog)])
    if not row or row[1] != expected:
        raise Refusal("This catalog belongs to another installation. Run this tool against its "
                      "registered data root; a copied catalog is never adopted.")
    return catalog, version


def take_lease(root):
    """Refuse while a host holds the installation's lease; the lease is held
    for the rest of this process, so the host cannot start mid-command."""
    try:
        acquire(root)
    except ValueError as error:
        raise Refusal(f"{error} Stop the host for this installation before running offline recovery.") from None


def journal_rows(db, scope=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_journal'").fetchone():
        return []
    columns = ("id", "mind", "operation", "state", "detail", "created", "updated")
    statement = f"SELECT {','.join(columns)} FROM storage_journal"
    parameters = ()
    if scope is not None:
        statement += " WHERE mind=?"
        parameters = (scope,)
    result = []
    for row in db.execute(statement + " ORDER BY updated", parameters):
        item = dict(zip(columns, row))
        try:
            item["detail"] = json.loads(item["detail"]) if item["detail"] else None
        except ValueError:
            item["detail"] = None
        item["recoverable"] = item["state"] != "done"
        result.append(item)
    return result


def source_state(detail):
    """Whether the retired legacy file is still the exact object recorded."""
    if not isinstance(detail, dict) or not isinstance(detail.get("source"), str):
        return None
    recorded = detail.get("sourceId")
    if not isinstance(recorded, (list, tuple)) or len(recorded) != 2:
        return None
    try:
        return "verified" if identity(Path(detail["source"])) == tuple(recorded) else "diverged"
    except (OSError, ValueError):
        return "missing"


def archive_state(path, expected):
    """`verified`, `missing`, `diverged` or `unindexed` for a retirement archive."""
    if not path:
        return "missing"
    path = Path(path)
    try:
        if not path.is_file():
            return "missing"
        if not isinstance(expected, str) or file_digest(path) != expected:
            return "diverged"
    except (OSError, ValueError):
        return "missing"
    return "verified"


def archive_index(db, scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='backup_index'").fetchone():
        return []
    return [dict(zip(("mind", "path", "kind", "created", "bytes", "verified", "sha256"), row))
            for row in db.execute("""SELECT mind,path,kind,created,bytes,verified,sha256 FROM backup_index
                WHERE mind=? AND kind='migration-archive'""", (scope,))]


def settings(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_settings'").fetchone():
        return {}
    row = db.execute("""SELECT mycelium_root, backup_root, backup_interval_hours, backup_retention,
        volume_dev, volume_ino, backup_dev, backup_ino FROM storage_settings WHERE singleton=1""").fetchone()
    if row is None:
        return {}
    keys = ("myceliumRoot", "backupRoot", "backupIntervalHours", "backupRetention",
            "volumeDev", "volumeIno", "backupDev", "backupIno")
    return dict(zip(keys, row))


def registered_minds(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mycelia'").fetchone():
        return []
    rows = db.execute("SELECT id,name,layout,slug FROM mycelia ORDER BY normalized_name,id").fetchall()
    bindings = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='identity_bindings'").fetchone():
        bindings = dict(db.execute("SELECT scope,identity FROM identity_bindings"))
    return [dict(id=row[0], name=row[1], layout=row[2], slug=row[3], identity=bindings.get(row[0]))
            for row in rows]


def status(root, catalog, version):
    take_lease(root)
    try:
        with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            stored = settings(db)
            minds = registered_minds(db)
            journal = journal_rows(db)
            retired = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_retirement'").fetchone():
                for scope, in db.execute("SELECT scope FROM storage_retirement"):
                    retired[scope] = retired_detail(db, scope)
            for item in journal:
                if item["operation"] == "migrate" and item["state"] == "done" and item["mind"] not in retired:
                    retired[item["mind"]] = item["detail"]
            inventories = []
            for mind in minds:
                indexes = archive_index(db, mind["id"])
                detail = retired.get(mind["id"]) or {}
                path = detail.get("archive") or (indexes[0]["path"] if indexes else None)
                expected = detail.get("archiveHash") or (indexes[0]["sha256"] if indexes else None)
                state = archive_state(path, expected)
                mycelium = Path(stored.get("myceliumRoot") or root)
                if mind["layout"] == "manifest" and isinstance(mind["slug"], str):
                    store = mycelium / mind["slug"] / "store.sqlite3"
                else:
                    store = root / f"{mind['id']}.sqlite3"
                minted = dict(mind,
                              store=str(store), storeState="present" if store.is_file() else "missing",
                              retiredSource=detail.get("source"),
                              retiredSourceState=source_state(detail),
                              archive=path, archiveState=state,
                              archiveIndexed=bool(indexes), archiveDigest=expected)
                inventories.append(minted)
            archives = _archives(db, minds)
    except sqlite3.DatabaseError as error:
        raise Refusal(f"The catalog could not be read without changing it: {error}") from None
    mycelium = Path(stored.get("myceliumRoot") or root)
    try:
        volume_available = mycelium.is_dir() and (
            stored.get("volumeDev") is None or identity(mycelium) == (stored["volumeDev"], stored["volumeIno"]))
    except (OSError, ValueError):
        volume_available = False
    return {
        "schema": SCHEMA,
        "dataRoot": str(root),
        "catalog": str(catalog),
        "catalogSchema": version,
        "lease": "held",
        "settings": stored,
        "root": {"path": str(mycelium), "registered": bool(stored.get("myceliumRoot")),
                 "available": volume_available,
                 "device": stored.get("volumeDev"), "inode": stored.get("volumeIno")},
        "minds": inventories,
        "journal": journal,
        "migrationArchives": archives,
        "retiredSources": [
            dict(mind=mind["id"], source=(retired.get(mind["id"]) or {}).get("source"),
                 state=source_state(retired.get(mind["id"])),
                 archive=(retired.get(mind["id"]) or {}).get("archive"),
                 archiveState=archive_state((retired.get(mind["id"]) or {}).get("archive"),
                                            (retired.get(mind["id"]) or {}).get("archiveHash")))
            for mind in minds],
    }


def _archives(db, minds):
    result = []
    for mind in minds:
        for item in archive_index(db, mind["id"]):
            result.append(dict(mind=item["mind"], path=item["path"], sha256=item["sha256"],
                               bytes=item["bytes"], state=archive_state(item["path"], item["sha256"])))
    return result


def print_status(payload, as_json):
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    root = payload["root"]
    print(f"data root: {payload['dataRoot']} (lease {payload['lease']})")
    print(f"mycelium:  {root['path']} registered={root['registered']} available={root['available']}")
    for mind in payload["minds"]:
        print(f"mind {mind['id']}  layout={mind['layout']}  store={mind['storeState']}")
        if mind["retiredSource"]:
            print(f"  retired source: {mind['retiredSource']} ({mind['retiredSourceState']})")
        if mind["archive"]:
            print(f"  archive: {mind['archive']} ({mind['archiveState']}, indexed={mind['archiveIndexed']})")
    for item in payload["journal"]:
        detail = item["detail"] or {}
        print(f"journal {item['mind']} {item['operation']} {item['state']}"
              f" recoverable={item['recoverable']}")
        if isinstance(detail.get("archive"), str):
            print(f"  planned archive: {detail['archive']}")
        if isinstance(detail.get("archiveHash"), str):
            print(f"  archive sha256: {detail['archiveHash']}")
    for item in payload["retiredSources"]:
        print(f"retired {item['mind']}: {item['state']}")


def library(arguments, root):
    return Library(root, source_root(arguments))


def print_result(payload, as_json):
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    for key in ("scope", "action", "state", "layout"):
        if key in payload:
            print(f"{key}: {payload[key]}")
    if payload.get("journal"):
        print(f"journal: {payload['journal']['state']}")


def recover(arguments):
    root = data_root(arguments)
    verified_catalog(root)
    lib = library(arguments, root)
    result = lib.recover_migration(arguments.scope, action="resume")
    print_result(result, arguments.json)
    return 0


def abandon(arguments):
    root = data_root(arguments)
    verified_catalog(root)
    if arguments.confirm != arguments.scope:
        raise Refusal("Type the scope exactly in --confirm to abandon an interrupted migration.")
    lib = library(arguments, root)
    result = lib.recover_migration(arguments.scope, action="abandon")
    print_result(result, arguments.json)
    return 0


def restore_source(arguments):
    root = data_root(arguments)
    catalog, _version = verified_catalog(root)
    take_lease(root)
    scope = arguments.scope
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
        rows = journal_rows(db, scope)
        detail = retired_detail(db, scope) or (rows[-1]["detail"] if rows else None) or {}
        indexes = archive_index(db, scope)
        state = archive_state(detail.get("archive"), detail.get("archiveHash"))
    raise Refusal(
        "The library has no supported offline restore-source operation; the retired legacy "
        f"source is left untouched (source state: {source_state(detail)}, archive state: {state}, "
        f"indexed: {bool(indexes)}). Restore a portable archive with the normal restore path.")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="recover_storage.py",
        description="Guarded offline recovery for Control Room Mycelium storage (audit MA-2).",
        epilog="Start with `status`. Stop the host first: every command takes the installation "
               "lease and refuses while a host holds it. This tool is offline only; no HTTP route "
               "reaches it. See the module docstring for preconditions and limits.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-root", default=str(default_root()),
                        help="registered data root (default: $CONTROL_ROOM_DATA_ROOT or the XDG data root)")
    parser.add_argument("--mycelium-source", default=os.environ.get("CONTROL_ROOM_MYCELIUM_SOURCE")
                        or str(Path.home() / "Ninereeds/Mycelium"),
                        help="native Mycelium source checkout (default: $CONTROL_ROOM_MYCELIUM_SOURCE)")
    commands = parser.add_subparsers(dest="command", required=True)
    status_parser = commands.add_parser("status", help="read-only journal, root and archive inventory")
    status_parser.add_argument("--json", action="store_true", help="machine-readable JSON")
    recover_parser = commands.add_parser("recover", help="resume or publish the interrupted migration")
    recover_parser.add_argument("scope")
    recover_parser.add_argument("--json", action="store_true", help="machine-readable JSON")
    for name, help_text in (("abandon", "discard one copy-phase or invalid attempt"),
                            ("discard", "alias for abandon")):
        discard = commands.add_parser(name, help=help_text)
        discard.add_argument("scope")
        discard.add_argument("--confirm", required=True, metavar="SCOPE",
                             help="repeat the scope exactly")
        discard.add_argument("--json", action="store_true", help="machine-readable JSON")
    restore = commands.add_parser("restore-source", help="report evidence; the library supports no offline restore")
    restore.add_argument("scope")
    return parser


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.command == "status":
            root = data_root(arguments)
            catalog, version = verified_catalog(root)
            print_status(status(root, catalog, version), arguments.json)
            return 0
        if arguments.command == "recover":
            return recover(arguments)
        if arguments.command in ("abandon", "discard"):
            return abandon(arguments)
        return restore_source(arguments)
    except (Refusal, InputError, ValueError, OSError, sqlite3.Error) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

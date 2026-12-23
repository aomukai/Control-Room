"""Adopt an existing Mycelium root into this installation's catalog.

A Mycelium directory produced by another installation (or moved from one) is a
first-class mind: this module previews such a root read-only and adopts its mind
directories without rewriting a single store byte and without minting an
identity. The manifests are the source of truth; the catalog rows and the
`storage_settings` root are written together in one transaction (contract §5).

A root is either a single manifest directory (`<path>/manifest.json`) or a
directory of `<slug>/manifest.json` mind directories. The owner claim file is
the only byte this module writes into the root, and it may replace a foreign
one: adoption is the explicit, confirmed transfer of ownership.
"""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os

from memories import InputError, checked_database, checked_path, name_key
import storage_authority as authority


def _candidate_directories(path):
    """The manifest directories of a root: the root itself, or its children."""
    if (path / "manifest.json").is_file():
        return [path]
    return sorted(child for child in path.iterdir()
                  if child.is_dir() and (child / "manifest.json").is_file())


def _scan(lib, path):
    """Describe every candidate mind directory of a root, read-only.

    A candidate is usable when its manifest parses to a named identity and its
    store opens. Nothing here registers, activates or repairs anything."""
    registered = set(lib.registered_ids())
    candidates = []
    for directory in _candidate_directories(path):
        manifest = lib.read_manifest(directory / "manifest.json")
        identity = manifest.get("identity") if manifest else None
        if not isinstance(identity, dict):
            identity = None
        scope = manifest.get("id") if manifest else None
        usable = (manifest is not None and identity is not None
                  and isinstance(scope, str)
                  and isinstance(identity.get("id"), str)
                  and isinstance(identity.get("name"), str) and identity["name"].strip())
        candidates.append({
            "directory": directory,
            "slug": directory.name,
            "manifest": manifest,
            "id": scope,
            "identity": identity,
            "name": identity.get("name") if identity else None,
            "valid": usable and lib._valid_store(directory / "store.sqlite3"),
            "registered": scope in registered,
        })
    return candidates


def _owner_state(lib, root):
    """`owned`, `foreign` or `absent` for the root's ownership claim."""
    try:
        recorded = (root / ".control-room-owner").read_text(encoding="utf-8")
    except OSError:
        return "absent"
    if recorded == json.dumps([lib._token, authority.identity(root)]):
        return "owned"
    return "foreign"


def preview(lib, path):
    """Preview an existing Mycelium root without mutating anything.

    Reports each manifest mind directory (id, identity, name, validity and
    whether its id is already registered) together with the ownership claim and
    whether adopting this root would conflict with the current storage
    configuration. Never writes, creates or repairs anything."""
    root = checked_path(path)
    if not root.is_dir():
        raise InputError("Choose an existing Mycelium directory.")
    lib._check_private(root.stat())
    candidates = _scan(lib, root)
    with closing(lib._catalog_db()) as db:
        registered = {scope: (layout, slug)
                      for scope, layout, slug in db.execute("SELECT id, layout, slug FROM mycelia")}
    conflict = lib.root == root or lib.mycelium_root != lib.root
    for candidate in candidates:
        known = registered.get(candidate["id"])
        if known and (known[0] != "manifest" or known[1] != candidate["slug"]):
            conflict = True
    return {
        "root": str(root),
        "owner": _owner_state(lib, root),
        "conflict": conflict,
        "candidates": [{key: candidate[key]
                        for key in ("slug", "id", "identity", "name", "valid", "registered")}
                       for candidate in candidates],
    }


def _write_claim(lib, root):
    """Take ownership of the root, replacing any foreign claim.

    The claim is durable before the catalog transaction so the adopted rows are
    never visible to a root this installation does not own."""
    claim = checked_database(root / ".control-room-owner")
    payload = json.dumps([lib._token, authority.identity(root)])
    with claim.open("w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    lib._fsync_directory(root)


def adopt(lib, path, *, scopes=None, confirm=False):
    """Register an existing Mycelium root's minds in this installation.

    `confirm` must be exactly True. `scopes` is None to adopt every valid
    candidate, or a list of mind ids to adopt a subset. No store byte is
    rewritten and no identity is minted: the manifests and their stores are
    registered as they are, and the root becomes this installation's Mycelium
    directory."""
    if confirm is not True:
        raise InputError("Confirm adoption of the existing Mycelium directory.")
    root = checked_path(path)
    if root == lib.root:
        raise InputError("Choose the Mycelium directory to adopt, not the data directory.")
    lib._validate_mycelium_root(root)
    if not root.is_dir():
        raise InputError("Choose an existing Mycelium directory.")
    lib._check_private(root.stat())
    if lib.mycelium_root != lib.root:
        raise InputError("An independent Mycelium directory is already configured.")
    candidates = _scan(lib, root)
    adoptable = {candidate["id"]: candidate for candidate in candidates if candidate["valid"]}
    if scopes is None:
        selected = [candidate for candidate in candidates if candidate["valid"]]
    else:
        selected = []
        for scope in scopes:
            candidate = adoptable.get(scope)
            if candidate is None:
                raise InputError("Choose an adoptable mind from this Mycelium directory.")
            selected.append(candidate)
    for candidate in selected:
        if candidate["registered"]:
            raise InputError("That mind is already registered.")

    _write_claim(lib, root)
    info = root.stat()
    now = datetime.now(timezone.utc).isoformat()
    bindings = {}
    with closing(lib._catalog_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for candidate in selected:
            identity = candidate["identity"]
            directory = candidate["directory"]
            name = candidate["name"]
            fingerprint = sha256((directory / "manifest.json").read_bytes()).hexdigest()
            db.execute("INSERT OR IGNORE INTO identities (id, name) VALUES (?,?)",
                       (identity["id"], identity["name"]))
            db.execute("""INSERT INTO mycelia (id, name, normalized_name, layout, slug, manifest_fingerprint)
                VALUES (?,?,?,?,?,?)""",
                (candidate["id"], name, name_key(name), "manifest", candidate["slug"], fingerprint))
            db.execute("INSERT INTO identity_bindings (scope, identity) VALUES (?,?)",
                       (candidate["id"], identity["id"]))
            binding = json.dumps(["manifest", candidate["slug"], identity["id"],
                                  authority.identity(directory),
                                  authority.identity(directory / "store.sqlite3")])
            bindings[candidate["id"]] = binding
            db.execute("INSERT OR REPLACE INTO store_bindings (scope, binding) VALUES (?,?)",
                       (candidate["id"], binding))
        db.execute("""INSERT INTO storage_settings
            (singleton, mycelium_root, volume_dev, volume_ino, updated)
            VALUES (1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET
            mycelium_root=excluded.mycelium_root, volume_dev=excluded.volume_dev,
            volume_ino=excluded.volume_ino, updated=excluded.updated""",
            (str(root), info.st_dev, info.st_ino, now))
    lib.mycelium_root = root
    lib.volume_error = None
    with closing(lib._catalog_db()) as db:
        for candidate in selected:
            if lib._binding(db, candidate["id"]) != bindings[candidate["id"]]:
                raise InputError("The adopted mind does not match its registration.")
    return {
        "myceliumRoot": str(root),
        "adopted": [{"id": candidate["id"], "slug": candidate["slug"], "name": candidate["name"]}
                    for candidate in selected],
        "changed": True,
    }

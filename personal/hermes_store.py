"""Share one validated Hermes tool store across conversation profiles.

Hermes resolves its data root from ``HOME`` and provisions its pinned
toolchain into ``<root>/tools``. Every ACP conversation runs with
``HOME=/profile``, so each profile re-downloads the same ~1.5 GB tree.
Mercury already understands ``HERMES_RUNTIME_DIR``: pointing it at one
shared, validated store lets every profile use the same bytes instead of
copying them.

This module is the offline half: it derives the generation key for a
checkout, validates a store against that checkout's pins with Mercury's own
``scripts/tool_store_pins.py``, promotes a profile store into a validated
generation, and reclaims the redundant per-profile ``.hermes/tools`` trees
once the shared store is in place. Nothing here mutates disk unless the
caller asks for it with ``apply=True``.
"""

from pathlib import Path
import argparse
import fcntl
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile


STORE_PARENT = "hermes-runtime"
SANDBOX_TARGET = "/runtime/hermes-tools"
RUNTIME_DIR_ENV = "HERMES_RUNTIME_DIR"
PROFILE_PARENT = "acp-profiles"
HERMES_HOME_DIR = ".hermes"
PIN_CHECKER = "scripts/tool_store_pins.py"
CURRENT_LINK = "current"

GENERATIONS_DIR = "generations"
HOST_LOCK = "personal-host.lock"
HOST_LIVE_ERROR = "a Control Room host is running"


def store_parent(data_root):
    """The directory under ``data_root`` that holds shared generations."""
    return Path(data_root) / STORE_PARENT


def generation_key(hermes_root):
    """A short, stable key for a checkout's toolchain triple.

    The key folds the target triple, the pinned lockfile and the resolved
    checkout path, so two checkouts with identical pins share one generation
    while either a lock change or a different checkout yields a new one.
    """
    root = Path(hermes_root)
    lock = root / "pm" / "lock.json"
    try:
        lock_bytes = lock.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read {lock}: {exc}") from exc
    triple = f"{platform.machine()}-{sys.platform}"
    material = "\0".join((triple, hashlib.sha256(lock_bytes).hexdigest(), str(root.resolve())))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def generation_dir(data_root, hermes_root):
    """``store_parent/generations/<key>`` for ``hermes_root``."""
    return store_parent(data_root) / GENERATIONS_DIR / generation_key(hermes_root)


def current_generation(data_root):
    """The published generation, or ``None`` when it is absent or unusable."""
    parent = store_parent(data_root)
    link = parent / CURRENT_LINK
    try:
        target = Path(os.readlink(link))
    except OSError:
        return None
    if not target.is_absolute():
        target = link.parent / target
    try:
        resolved = target.resolve()
        base = parent.resolve()
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    if not resolved.is_relative_to(base):
        return None
    return resolved


def hermes_checkout(config):
    """The Hermes checkout behind an ACP runtime config, or ``None``.

    Only a runtime whose command is the ``hermes`` launcher is considered;
    its resolved path is walked upwards for the directory holding
    ``pm/lock.json``.
    """
    if not isinstance(config, dict):
        return None
    command = config.get("command")
    if not command:
        return None
    if not Path(command).name.startswith("hermes"):
        return None
    try:
        resolved = Path(command).resolve()
    except OSError:
        return None
    for parent in resolved.parents:
        if (parent / "pm" / "lock.json").is_file():
            return parent
    return None


def validate(store, hermes_root):
    """True only when Mercury's pin checker accepts ``store`` for the checkout."""
    root = Path(hermes_root)
    if not (root / PIN_CHECKER).is_file():
        return False
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", PIN_CHECKER, str(root), str(store)],
            cwd=str(root), capture_output=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def bindings(data_root, hermes_root):
    """The sandbox mount and environment for a validated shared store.

    Returns ``([(generation, SANDBOX_TARGET)], {RUNTIME_DIR_ENV: SANDBOX_TARGET})``
    when the current generation belongs to this checkout's key and Mercury
    validates it, else ``None`` so callers keep their existing behaviour.
    """
    current = current_generation(data_root)
    if current is None:
        return None
    try:
        key = generation_key(hermes_root)
    except ValueError:
        return None
    if current.name != key:
        return None
    if not validate(current, hermes_root):
        return None
    return ([(current, SANDBOX_TARGET)], {RUNTIME_DIR_ENV: SANDBOX_TARGET})


def _tree_bytes(path):
    """Size of a regular file tree, never following symlinks."""
    path = Path(path)
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    if not path.is_dir():
        return 0
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            entries = os.scandir(current)
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    return total


def _present(path):
    """True when something (including a dangling symlink) occupies ``path``."""
    return path.exists() or path.is_symlink()


def _child_dirs(parent):
    """Immediate real (non-symlink) child directories of ``parent``."""
    if not parent.is_dir() or parent.is_symlink():
        return []
    return sorted(entry for entry in parent.iterdir()
                  if entry.is_dir() and not entry.is_symlink())


def profile_stores(data_root):
    """Every conversation profile that holds a ``.hermes`` tree."""
    parent = Path(data_root) / PROFILE_PARENT
    out = []
    for runtime in _child_dirs(parent):
        for profile in _child_dirs(runtime):
            home = profile / HERMES_HOME_DIR
            if not _present(home):
                continue
            tools = home / "tools"
            cache = home / "cache"
            installs = home / "installs"
            out.append({
                "runtime": runtime.name,
                "conversation": profile.name,
                "profile": profile,
                "home": home,
                "tools": tools if _present(tools) else None,
                "cache": cache if _present(cache) else None,
                "installs": installs if _present(installs) else None,
                "bytes": _tree_bytes(tools) + _tree_bytes(cache),
            })
    return out


def _select_source(data_root, hermes_root):
    """The newest validated profile tool store, or ``None``.

    Candidate order is newest-first by the ``facts.json`` a store records
    its installs in.
    """
    candidates = []
    for entry in profile_stores(data_root):
        store = entry["tools"]
        if store is None or not store.is_dir() or store.is_symlink():
            continue
        facts = store / "facts.json"
        try:
            stamp = facts.stat().st_mtime
        except OSError:
            try:
                stamp = store.stat().st_mtime
            except OSError:
                continue
        candidates.append((stamp, store))
    for _, store in sorted(candidates, key=lambda item: item[0], reverse=True):
        if validate(store, hermes_root):
            return store
    return None


def _link_tree(source, target):
    """Populate ``target`` from ``source``, hardlink-first. Returns bytes added."""
    source = Path(source)
    total = 0
    for root, dirs, files in os.walk(source, followlinks=False):
        root = Path(root)
        dest_root = target / root.relative_to(source)
        dirs[:] = [name for name in dirs if not (root / name).is_symlink()]
        try:
            dest_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        for name in files:
            src = root / name
            dest = dest_root / name
            if src.is_symlink():
                if dest.exists() or dest.is_symlink():
                    continue
                try:
                    os.symlink(os.readlink(src), dest)
                except OSError:
                    continue
                continue
            try:
                stat = src.stat()
            except OSError:
                continue
            try:
                if (dest.exists() and not dest.is_symlink()
                        and dest.stat().st_size == stat.st_size
                        and int(dest.stat().st_mtime) == int(stat.st_mtime)):
                    continue
            except OSError:
                pass
            try:
                os.link(src, dest)
            except OSError:
                try:
                    shutil.copy2(src, dest)
                except OSError:
                    continue
            total += stat.st_size
    return total


def _publish_current(data_root, generation):
    """Point ``store_parent/CURRENT_LINK`` at ``generation`` atomically."""
    link = store_parent(data_root) / CURRENT_LINK
    tmp = link.with_name(f"{CURRENT_LINK}.tmp-{os.getpid()}")
    try:
        tmp.unlink(missing_ok=True)
        os.symlink(str(generation), tmp)
        os.replace(tmp, link)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return str(exc)
    return None


def promote(data_root, hermes_root, *, source=None, apply=False):
    """Build a validated shared generation from a profile tool store."""
    result = {"ok": False, "generation": None, "source": None, "bytes": 0,
              "applied": False, "error": None, "validated": False}
    if hermes_root is None:
        result["error"] = "a Hermes checkout root is required to promote"
        return result
    root = Path(hermes_root)
    try:
        generation = generation_dir(data_root, root)
    except ValueError as exc:
        result["error"] = str(exc)
        return result
    result["generation"] = str(generation)

    store = Path(source) if source is not None else _select_source(data_root, root)
    if store is None:
        result["error"] = "no validated profile tool store is available to promote"
        return result
    result["source"] = str(store)
    if not store.is_dir() or store.is_symlink():
        result["error"] = f"source store is not a directory: {store}"
        return result
    if not validate(store, root):
        result["error"] = f"source store does not hold this checkout's pins: {store}"
        return result

    if not apply:
        result["ok"] = True
        result["bytes"] = _tree_bytes(store)
        return result

    parent = store_parent(data_root)
    generations = parent / GENERATIONS_DIR
    try:
        generations.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".promote-", dir=str(generations)))
    except OSError as exc:
        result["error"] = str(exc)
        return result
    try:
        written = _link_tree(store, staging)
        if not validate(staging, root):
            result["error"] = "promoted generation failed validation"
            shutil.rmtree(staging, ignore_errors=True)
            return result
        result["validated"] = True
        if generation.is_symlink() or generation.is_file():
            generation.unlink()
        elif generation.is_dir():
            shutil.rmtree(generation, ignore_errors=True)
        os.rename(staging, generation)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        result["error"] = str(exc)
        return result

    error = _publish_current(data_root, generation)
    if error is not None:
        result["error"] = error
        return result
    result.update(ok=True, bytes=written, applied=True)
    return result


def _host_live(data_root):
    """True when another process holds the host lock for ``data_root``."""
    lock = Path(data_root) / HOST_LOCK
    if not lock.exists() and not lock.is_symlink():
        return False
    try:
        fd = os.open(lock, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _tools_entries(data_root):
    """``(profile, tools)`` for every profile whose ``.hermes`` names ``tools``."""
    out = []
    for entry in profile_stores(data_root):
        tools = entry["tools"]
        if tools is not None:
            out.append((entry["profile"], tools))
    return out


def _tools_guard(profile, tools):
    """Re-check, on resolved paths, that ``tools`` is the profile's ``.hermes/tools``."""
    if tools.name != "tools":
        return False
    try:
        resolved = tools.resolve()
        expected = Path(profile).resolve() / HERMES_HOME_DIR
    except OSError:
        return False
    return resolved.name == "tools" and resolved.parent == expected


def reclaim(data_root, hermes_root, *, apply=False):
    """Remove the redundant per-profile ``.hermes/tools`` trees.

    Refused while another Control Room host is running, or unless a shared
    generation is validated for ``hermes_root``: without a usable shared store
    a profile would only have to provision its own tools again. Only the entry
    named exactly ``tools`` under a profile's ``.hermes`` is ever considered.
    """
    data_root = Path(data_root)
    refused = {"applied": False, "ok": False, "removable": [], "bytes": 0, "error": None}
    if _host_live(data_root):
        refused["error"] = HOST_LIVE_ERROR
        return refused
    usable = None
    if hermes_root is not None:
        try:
            usable = bindings(data_root, hermes_root)
        except (OSError, ValueError):
            usable = None
    if usable is None:
        refused["error"] = "no shared store is validated for this checkout"
        return refused

    removable = [{"profile": str(profile), "tools": str(tools), "bytes": _tree_bytes(tools)}
                 for profile, tools in _tools_entries(data_root)]
    result = {"applied": False, "ok": True, "removable": removable,
              "bytes": sum(entry["bytes"] for entry in removable), "error": None}
    if not apply:
        return result

    removed = []
    total = 0
    for entry in removable:
        tools = Path(entry["tools"])
        if tools.is_symlink() or tools.is_file():
            try:
                tools.unlink()
            except OSError:
                continue
            removed.append(str(tools))
            total += entry["bytes"]
            continue
        if not tools.is_dir():
            continue
        if not _tools_guard(Path(entry["profile"]), tools):
            continue
        try:
            shutil.rmtree(tools)
        except OSError:
            continue
        removed.append(str(tools))
        total += entry["bytes"]
    result.update(applied=True, removed=removed, bytes=total)
    return result


def report(data_root, hermes_root=None):
    """A cheap snapshot of the shared store and the profiles it may replace."""
    data_root = Path(data_root)
    parent = store_parent(data_root)
    current = current_generation(data_root)
    key = None
    if hermes_root is not None:
        try:
            key = generation_key(hermes_root)
        except ValueError:
            key = None
    generations = []
    generations_bytes = 0
    for generation in _child_dirs(parent / GENERATIONS_DIR):
        if generation.name.startswith("."):
            continue
        generations.append(str(generation))
        generations_bytes += _tree_bytes(generation)
    profiles = profile_stores(data_root)
    shared = (current is not None and key is not None and current.name == key
              and validate(current, hermes_root))
    return {
        "data_root": str(data_root),
        "store_parent": str(parent),
        "current": str(current) if current is not None else None,
        "generation_key": key,
        "generations": generations,
        "profiles": profiles,
        "profile_bytes": sum(entry["bytes"] for entry in profiles),
        "generations_bytes": generations_bytes,
        "shared": shared,
    }


def _print_result(result, as_json):
    if as_json:
        print(json.dumps(result, indent=2, default=str))
        return
    for key, value in result.items():
        print(f"{key}: {value}")


def _default_data_root():
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    return base / "control-room/personal"


def _default_hermes_root():
    """The checkout named by ``CONTROL_ROOM_HERMES_ROOT``, or ``None``."""
    configured = os.environ.get("CONTROL_ROOM_HERMES_ROOT")
    return Path(configured) if configured else None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hermes_store", description=__doc__)
    parser.add_argument("command", choices=("report", "promote", "reclaim"))
    parser.add_argument("--data-root", type=Path, default=_default_data_root())
    parser.add_argument("--hermes-root", type=Path, default=None)
    parser.add_argument("--source", type=Path, default=None)
    parser.add_argument("--apply", action="store_true",
                        help="mutate disk; without it the plan is printed")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "report":
        result = report(args.data_root, args.hermes_root)
        _print_result(result, args.json)
        return 0

    hermes_root = args.hermes_root if args.hermes_root is not None else _default_hermes_root()
    if hermes_root is None:
        parser.error("--hermes-root is required for promote and reclaim "
                     "(or set CONTROL_ROOM_HERMES_ROOT)")
    if args.command == "promote":
        result = promote(args.data_root, hermes_root, source=args.source, apply=args.apply)
    else:
        result = reclaim(args.data_root, hermes_root, apply=args.apply)
    _print_result(result, args.json)
    # Without --apply nothing mutates, so a plan always exits 0; only a
    # refused or failed mutation is an error.
    return 1 if args.apply and not result.get("ok") else 0


if __name__ == "__main__":
    raise SystemExit(main())

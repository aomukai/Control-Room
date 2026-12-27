"""Keep runtime profiles bounded: remove caches and logs after their turn.

Conversation sessions stay on disk so the next turn can resume, but native
extractions, shader/prompt caches and per-turn logs are disposable. The
mycelium is the only long-term store.

This module also owns the operator surface for those trees (contract §8.3):
the inventory of the managed per-conversation profile stores and the per-mind
task scratch tree, and the guarded deletion of an item that is provably
inactive and provably inside a managed root.
"""

from datetime import datetime, timezone
from pathlib import Path
import os
import shutil
import sys


# "ide-tmp" is deliberately absent from both tuples: it holds the conversation-
# scoped scratch that /tmp symlinks to inside the sandbox (agent_sandbox), so
# turn cleanup, continuation and startup sweeps must preserve it. Isolation
# comes from the per-conversation profile directory, never from deletion.
ACP_VOLATILE = (
    ".omp/natives", ".omp/cache", ".omp/logs", ".omp/run",
    ".omp/agent/cache", ".omp/agent/models.db", ".omp/agent/models.db-shm",
    ".omp/agent/models.db-wal", ".cache", ".dotnet", ".o2",
)
WORKBENCH_VOLATILE = (
    ".bun", ".cache", ".omp/cache", ".omp/logs", ".omp/run",
    ".omp/agent/cache", ".omp/agent/models.db", ".omp/agent/models.db-shm",
    ".omp/agent/models.db-wal",
)
NATIVE_VOLATILE = (
    ".codex/cache", ".codex/logs_2.sqlite", ".codex/logs_2.sqlite-shm",
    ".codex/logs_2.sqlite-wal", ".codex/logs_2.sqlite-journal",
    ".codex/models_cache.json", ".codex/prompts", ".codex/tmp",
)


def _remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _clean_local(root):
    """Remove .local except OpenCode's session database and its sidecars."""
    local = root / ".local"
    if not local.exists() and not local.is_symlink():
        return
    if local.is_symlink() or local.is_file():
        _remove(local)
        return
    keep = local / "share" / "opencode"
    if keep.is_symlink() or not keep.is_dir():
        _remove(local)
        return
    for entry in local.iterdir():
        if entry.name != "share":
            _remove(entry)
    share = keep.parent
    for entry in share.iterdir():
        if entry.name != "opencode":
            _remove(entry)
    _remove(keep / "log")


def _prune_sessions(profile, kind, keep_session):
    if not isinstance(keep_session, str) or not keep_session:
        return
    if kind == "acp":
        root = profile / ".omp" / "agent" / "sessions" / "--workspace--"
        if not root.is_dir() or root.is_symlink():
            return
        for entry in root.iterdir():
            name = entry.name
            if name.endswith(f"_{keep_session}.jsonl") or name.endswith(f"_{keep_session}"):
                continue
            _remove(entry)
    elif kind == "workbench":
        for lane in ("recall", "plain"):
            root = profile / "workbench-sessions" / lane
            if not root.is_dir() or root.is_symlink():
                continue
            for entry in root.iterdir():
                if entry.name.endswith(f"_{keep_session}.jsonl"):
                    continue
                _remove(entry)


def clean_profile(profile, *, kind="acp", keep_session=None):
    """Remove disposable entries from one runtime profile, preserving sessions."""
    root = Path(profile)
    if not root.is_dir() or root.is_symlink():
        return
    paths = {"acp": ACP_VOLATILE, "workbench": WORKBENCH_VOLATILE, "native": NATIVE_VOLATILE}[kind]
    for relative in paths:
        _remove(root / relative)
    if kind in ("acp", "workbench"):
        _clean_local(root)
    _prune_sessions(root, kind, keep_session)


# The managed runtime trees: (store directory, cleanup kind, nested). A nested
# store groups its profiles under the runtime or card id that owns them; the
# native store keeps them directly under its own root (contract §8.3).
PROFILE_STORES = (
    ("acp-profiles", "acp", True),
    ("omp-sdk-profiles", "workbench", True),
    ("native-profiles", "native", False),
)
SCRATCH_STORE = "scratch"


def _directories(path):
    """Immediate real subdirectories of a directory; a symlink is never one."""
    try:
        entries = list(os.scandir(path))
    except OSError:
        return []
    return [entry for entry in entries if entry.is_dir(follow_symlinks=False)]


def _managed_items(root):
    """(kind, runtime, conversation, mind, task, path) for every managed item.

    Only real directories at the exact managed depth are reported, so a
    symlinked profile — or a symlinked store — is never inventoried and can
    therefore never be deleted through this module."""
    found = []
    for name, kind, nested in PROFILE_STORES:
        store = root / name
        if store.is_symlink() or not store.is_dir():
            continue
        if nested:
            for runtime in _directories(store):
                for profile in _directories(runtime.path):
                    found.append((kind, runtime.name, profile.name, None, None, Path(profile.path)))
        else:
            for profile in _directories(store):
                found.append((kind, None, profile.name, None, None, Path(profile.path)))
    scratch = root / SCRATCH_STORE
    if not scratch.is_symlink() and scratch.is_dir():
        for mind in _directories(scratch):
            for task in _directories(mind.path):
                found.append(("scratch", None, None, mind.name, task.name, Path(task.path)))
    return found


def _tree_metrics(path):
    """(bytes, newest mtime) of a directory tree, never following a symlink."""
    size = 0
    newest = None
    stack = [path]
    while stack:
        for entry in _entries(stack.pop()):
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if newest is None or info.st_mtime > newest:
                newest = info.st_mtime
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            else:
                size += info.st_size
    return size, newest


def _entries(path):
    try:
        return list(os.scandir(path))
    except OSError:
        return []


def live_conversations(candidates):
    """Conversation ids a live process still names (Linux /proc only).

    The host's registry knows its own sessions; a runtime started by anything
    else is visible only as a process, which is what the reclaim procedure
    checks. A platform without /proc returns nothing, leaving the caller's own
    live set as the only evidence."""
    candidates = {candidate for candidate in candidates if candidate}
    if not candidates or not sys.platform.startswith("linux"):
        return set()
    found = set()
    try:
        processes = os.listdir("/proc")
    except OSError:
        return found
    for name in processes:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                command = handle.read(65536).decode("utf-8", "replace")
        except OSError:
            continue
        for candidate in candidates - found:
            if candidate in command:
                found.add(candidate)
    return found


def _classify(path, conversation, live, resumable, blocked):
    """The lifecycle state of one managed item, most severe first (§8.3)."""
    if blocked:
        return "retained", blocked
    if conversation and conversation in live:
        return "active", "a live session or process is using it"
    if conversation and conversation in resumable:
        return "resumable", "a saved checkpoint or pending decision still owes it"
    scratch = path / "ide-tmp"
    if scratch.is_symlink() or scratch.is_dir():
        return "retained", "it holds ide-tmp scratch"
    return "inactive", ""


def runtime_inventory(data_root, *, live=(), resumable=(), blocked=None, sizes=True):
    """Every managed runtime item with its lifecycle state (contract §8.3).

    ``live`` and ``resumable`` are conversation ids the caller knows durably;
    ``blocked`` names a state that could not be read, which retains every item
    instead of guessing it is inactive. Only an ``inactive`` item is eligible
    for deletion, and ``delete_runtime_items`` re-derives that itself."""
    root = Path(os.path.realpath(data_root))
    items = _managed_items(root)
    live = set(live) | live_conversations({item[2] for item in items})
    resumable = set(resumable)
    result = []
    for kind, runtime, conversation, mind, task, path in items:
        size, newest = _tree_metrics(path) if sizes else (0, None)
        try:
            info = path.stat()
        except OSError:
            info = None
        state, reason = _classify(path, conversation, live, resumable, blocked)
        result.append({
            "id": path.relative_to(root).as_posix(),
            "kind": kind, "runtime": runtime, "conversation": conversation,
            "mind": mind, "task": task, "path": str(path),
            "bytes": size,
            # The platform's inode-change time where it has no birth time.
            "created": datetime.fromtimestamp(info.st_ctime, timezone.utc).isoformat() if info else None,
            "used": datetime.fromtimestamp(newest, timezone.utc).isoformat() if newest else None,
            "state": state, "reason": reason, "deletable": state == "inactive",
        })
    result.sort(key=lambda item: item["id"])
    return result


def _require_managed(root, path):
    """Refuse anything but a real directory strictly inside a managed root."""
    if path.is_symlink() or not path.is_dir():
        raise ValueError("That runtime item is not a directory this host manages.")
    if Path(os.path.realpath(path)) != path or root not in path.parents:
        raise ValueError("That runtime item resolves outside the managed runtime store.")


def delete_runtime_items(data_root, item_ids, *, live=(), resumable=()):
    """Remove the named runtime items, after validating every one of them.

    Validation is complete before the first removal, so a refused id leaves
    the tree untouched. An id is resolved through the inventory the host
    itself builds, so a caller can never name a path, a symlink, or an item
    that is active, resumable or retained (contract §8.3, acceptance test 9)."""
    root = Path(os.path.realpath(data_root))
    inventory = {item["id"]: item for item in
                 runtime_inventory(root, live=live, resumable=resumable, sizes=False)}
    targets = []
    for item_id in dict.fromkeys(item_ids):
        item = inventory.get(item_id)
        if item is None:
            raise ValueError("That runtime item is not part of the managed runtime store.")
        if not item["deletable"]:
            raise ValueError(f"That runtime item is {item['state']} and cannot be deleted.")
        _require_managed(root, Path(item["path"]))
        targets.append(item)
    removed = []
    for item in targets:
        size, _ = _tree_metrics(Path(item["path"]))
        shutil.rmtree(item["path"])
        removed.append({"id": item["id"], "kind": item["kind"], "bytes": size})
    return removed


def sweep_profiles(data_root):
    """Clean all known profile stores (startup/offline sweep)."""
    root = Path(data_root)
    # Detached agents can still be writing their sessions during startup.
    protected = {binding.parent.parent.name for binding in (root / "card-work").glob("*/*/*/binding")
                 if not (binding.parent / "result").exists()}
    for parent, kind in (("acp-profiles", "acp"),
                         ("omp-sdk-profiles", "workbench")):
        store = root / parent
        if not store.is_dir():
            continue
        for runtime_dir in store.iterdir():
            if not runtime_dir.is_dir() or runtime_dir.is_symlink():
                continue
            for profile in runtime_dir.iterdir():
                if profile.name not in protected and profile.is_dir() and not profile.is_symlink():
                    clean_profile(profile, kind=kind)
    native = root / "native-profiles"
    if native.is_dir():
        for profile in native.iterdir():
            if profile.is_dir() and not profile.is_symlink():
                clean_profile(profile, kind="native")

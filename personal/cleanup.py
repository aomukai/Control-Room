"""Keep runtime profiles bounded: remove caches and logs after their turn.

Conversation sessions stay on disk so the next turn can resume, but native
extractions, shader/prompt caches and per-turn logs are disposable. The
mycelium is the only long-term store.
"""

from pathlib import Path
import shutil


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


def sweep_profiles(data_root):
    """Clean all known profile stores (startup/offline sweep)."""
    root = Path(data_root)
    for parent, kind in (("acp-profiles", "acp"),
                         ("omp-sdk-profiles", "workbench")):
        store = root / parent
        if not store.is_dir():
            continue
        for runtime_dir in store.iterdir():
            if not runtime_dir.is_dir() or runtime_dir.is_symlink():
                continue
            for profile in runtime_dir.iterdir():
                if profile.is_dir() and not profile.is_symlink():
                    clean_profile(profile, kind=kind)
    native = root / "native-profiles"
    if native.is_dir():
        for profile in native.iterdir():
            if profile.is_dir() and not profile.is_symlink():
                clean_profile(profile, kind="native")

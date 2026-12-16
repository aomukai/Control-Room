"""Operator-wide agent run settings (auto-approve / "YOLO" mode).

The flag lives outside the runtimes so it can be toggled live: both the Codex
(native) and ACP/OMP runtimes read it fresh at the start of every turn. It only
relaxes the runtime's *own* approval prompts; the Bubblewrap sandbox that
confines the agent to its workspace is unaffected.
"""

import json
import os
import sys
from pathlib import Path
import stat
from tempfile import mkstemp

DEFAULTS = {"yolo": False, "sandbox": True}
_MAX_BYTES = 4096


def _path(data_root):
    return Path(data_root) / "agent-settings.json"


def read_settings(data_root):
    path = _path(data_root)
    windows = sys.platform == "win32"
    try:
        if windows:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                return dict(DEFAULTS)
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        else:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (not windows and info.st_mode & 0o077)):
                return dict(DEFAULTS)
            data = json.loads(file.read(_MAX_BYTES + 1))
    except (FileNotFoundError, OSError, ValueError):
        return dict(DEFAULTS)
    if not isinstance(data, dict):
        return dict(DEFAULTS)
    return {
        "yolo": data.get("yolo") is True,
        "sandbox": data.get("sandbox") is not False,
    }


def yolo_enabled(data_root):
    return read_settings(data_root)["yolo"] is True


def sandbox_enabled(data_root):
    """True unless the operator opted into running agents unconfined.

    When False the agent runtimes run with no namespace isolation and the whole
    host visible read-write (real files, real servers), instead of the default
    confined-to-its-workspace sandbox."""
    if data_root is None:
        return True
    return read_settings(data_root)["sandbox"] is True


def write_settings(data_root, *, yolo, sandbox=None):
    path = _path(data_root)
    if sandbox is None:
        # Preserve the operator's sandbox choice when a caller only toggles YOLO.
        sandbox = read_settings(data_root)["sandbox"]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = mkstemp(prefix=".agent-settings-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"version": 1, "yolo": bool(yolo), "sandbox": bool(sandbox)}, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return read_settings(data_root)

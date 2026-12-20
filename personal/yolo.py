"""Operator-wide agent run settings (auto-approve / "YOLO" mode).

The flag lives outside the runtimes so it can be toggled live: both the Codex
(native) and ACP/OMP runtimes read it fresh at the start of every turn. It only
relaxes the runtime's *own* approval prompts; the Bubblewrap sandbox that
confines the agent to its workspace is unaffected.
"""

import json
import os
import sys
from threading import Lock
from pathlib import Path
import stat
from tempfile import mkstemp

DEFAULTS = {"yolo": False, "sandbox": True}
_MAX_BYTES = 4096
_WRITE_LOCK = Lock()


def _path(data_root):
    return Path(data_root) / "agent-settings.json"


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate agent setting.")
    return data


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
                    or (not windows and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
                return dict(DEFAULTS)
            if info.st_size > _MAX_BYTES:
                return dict(DEFAULTS)
            data = json.loads(file.read(_MAX_BYTES + 1), object_pairs_hook=_unique_fields)
    except (OSError, ValueError, RecursionError):
        return dict(DEFAULTS)
    if not isinstance(data, dict):
        return dict(DEFAULTS)
    return {
        "yolo": data.get("yolo") is True,
        "sandbox": not (type(data.get("version")) is int and data["version"] == 2
                        and type(data.get("yolo")) is bool and data.get("sandbox") is False
                        and data.get("nativeAcknowledged") is True),
    }


def yolo_enabled(data_root):
    return read_settings(data_root)["yolo"] is True


def sandbox_enabled(data_root):
    """Only explicitly acknowledged writable IDE turns may run natively."""
    if data_root is None:
        return True
    return read_settings(data_root)["sandbox"] is True


def write_settings(data_root, *, yolo=None, sandbox=None, nativeAcknowledged=False):
    if any(type(flag) is not bool for flag in (yolo, sandbox) if flag is not None):
        raise ValueError("Expected boolean settings.")
    if sandbox is False and nativeAcknowledged is not True:
        raise ValueError("Acknowledge native host access before disabling sandboxing.")
    with _WRITE_LOCK:
        current = read_settings(data_root)
        return _save(data_root, current["yolo"] if yolo is None else yolo,
                     current["sandbox"] if sandbox is None else sandbox)


def _save(data_root, yolo, sandbox):
    path = _path(data_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = mkstemp(prefix=".agent-settings-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"version": 2, "yolo": yolo, "sandbox": sandbox,
                       "nativeAcknowledged": not sandbox}, file, separators=(",", ":"))
            file.flush()
            os.fsync(file.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return read_settings(data_root)

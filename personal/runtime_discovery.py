"""Discover known ACP entry points and store operator-registered local commands."""

import json
import os
import sys
from pathlib import Path
import platform
import re
import shutil
import stat
from tempfile import mkstemp
from uuid import uuid4

from memories import InputError, checked_path, clean_text

RUNTIME_ID = re.compile(r"[a-z0-9-]{1,48}")
COMMAND_NAME = re.compile(r"[a-zA-Z0-9._+-]+")
RESERVED = {"codex", "oh-my-pi", "omp-acp", "opencode", "gemini"}
MAX_CUSTOM = 24
MAX_CUSTOM_ENV = "CONTROL_ROOM_MAX_CUSTOM_RUNTIMES"
MAX_REGISTRY_BYTES = 256 * 1024
MAX_REGISTRY_BYTES_ENV = "CONTROL_ROOM_MAX_REGISTRY_BYTES"
_WINDOWS = sys.platform == "win32"


def max_custom():
    """The custom-runtime count cap: ``CONTROL_ROOM_MAX_CUSTOM_RUNTIMES`` or the default."""
    try:
        value = int(os.environ.get(MAX_CUSTOM_ENV, ""))
    except (TypeError, ValueError):
        return MAX_CUSTOM
    return value if value >= 0 else MAX_CUSTOM


def max_registry_bytes():
    """The settings-file byte cap: ``CONTROL_ROOM_MAX_REGISTRY_BYTES`` or the default."""
    try:
        value = int(os.environ.get(MAX_REGISTRY_BYTES_ENV, ""))
    except (TypeError, ValueError):
        return MAX_REGISTRY_BYTES
    return value if value > 0 else MAX_REGISTRY_BYTES


def executable(command):
    found = shutil.which(command) if isinstance(command, str) else None
    if found is None:
        return None
    try:
        path = Path(found).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return path if path.is_file() else None


def _binary(path):
    try:
        with path.open("rb") as file:
            magic = file.read(4)
    except OSError:
        return False
    if magic == b"\x7fELF":
        return True
    return _WINDOWS and (magic[:2] == b"MZ" or path.suffix.lower() in {".cmd", ".bat", ".com", ".exe"})


def _opencode_binary(path):
    if _binary(path):
        return path
    arch = {"x86_64": "x64", "AMD64": "x64", "aarch64": "arm64", "ARM64": "arm64"}.get(platform.machine())
    if not arch:
        return None
    if _WINDOWS:
        family, variants = "windows", ("",)
    else:
        family = "linux"
        variants = ("", "-baseline", "-musl", "-baseline-musl") if arch == "x64" else ("", "-musl")
    for ancestor in path.parents[:6]:
        modules = ancestor / "node_modules"
        for stem in (f"opencode-{family}-{arch}", f"@opencode/cli-{family}-{arch}"):
            for variant in variants:
                candidate = executable(str(modules / (stem + variant) / "bin/opencode"))
                if candidate and _binary(candidate):
                    return candidate
    return None


def _omp_adapter(path, omp):
    if not omp or not _binary(omp):
        return None
    mounts = [(omp, "/runtime/omp")]
    env = {"OMP_ACP_RUNTIME_COMMAND": "/runtime/omp"}
    if _binary(path):
        return {"command": str(path), "args": [], "mounts": mounts, "env": env}
    node = executable("node")
    if not node or not _binary(node):
        return None
    # npm installs the entry point beneath omp-acp. Mount that package only.
    for ancestor in path.parents[:4]:
        if ancestor.name != "omp-acp" or ancestor.parent.name != "node_modules":
            continue
        try:
            with (ancestor / "package.json").open(encoding="utf-8") as file:
                metadata = json.loads(file.read(16_384))
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(metadata, dict) or metadata.get("name") != "omp-acp":
            return None
        entry = path.relative_to(ancestor).as_posix()
        mounts.append((ancestor, "/runtime/omp-acp"))
        return {"command": str(node), "args": [f"/runtime/omp-acp/{entry}"], "mounts": mounts, "env": env}
    return None


def discovered():
    omp, adapter, opencode = (executable(name) for name in ("omp", "omp-acp", "opencode"))
    if omp:
        yield "oh-my-pi", "Oh My Pi", (
            {"command": str(omp), "args": ["acp"], "family": "oh-my-pi"} if _binary(omp) else None)
    if adapter:
        values = _omp_adapter(adapter, omp)
        if values is not None:
            # The adapter runs the mounted omp binary; its command is node, so
            # the OMP identity has to be declared rather than inferred from args.
            values["family"] = "oh-my-pi"
        yield "omp-acp", "Oh My Pi ACP adapter", values
    if opencode:
        binary = _opencode_binary(opencode)
        yield "opencode", "OpenCode", {"command": str(binary), "args": ["acp"]} if binary else None


def custom_row(row, *, existing=False):
    if not isinstance(row, dict) or set(row) - {"id", "name", "command", "args"}:
        raise InputError("Enter a name, executable and separate arguments.")
    key = row.get("id")
    if key is None and not existing:
        key = "custom-" + uuid4().hex
    if not isinstance(key, str) or key in RESERVED or not RUNTIME_ID.fullmatch(key):
        raise InputError("Choose a custom ID with lowercase letters, digits or hyphens, up to 48 characters.")
    name = clean_text(row.get("name"), label="Runtime name", max_bytes=64)
    command = clean_text(row.get("command"), label="Executable", max_bytes=512)
    args = row.get("args")
    if not (Path(command).is_absolute() or COMMAND_NAME.fullmatch(command)):
        raise InputError("Use an executable name on PATH or its absolute path.")
    if Path(command).name in {"sh", "bash", "dash", "zsh", "fish", "ksh", "ash", "csh", "tcsh", "env", "sudo"}:
        raise InputError("Choose the ACP executable itself.")
    if (
        not isinstance(args, list) or len(args) > 32
        or any(not isinstance(arg, str) for arg in args)
        or any(len(arg) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in arg) for arg in args)
        or any(ord(char) < 32 or ord(char) == 127 for char in name + command)
    ):
        raise InputError("Use up to 32 individual arguments without control characters.")
    return {"id": key, "name": name, "command": command, "args": list(args)}


class RuntimeSettings:
    def __init__(self, root):
        self.path = checked_path(root / "agent-runtimes.json")
        windows = sys.platform == "win32"
        try:
            if windows:
                if stat.S_ISLNK(os.lstat(self.path).st_mode):
                    raise ValueError("Invalid private agent runtime settings file.")
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            limit = max_registry_bytes()
            with os.fdopen(os.open(self.path, flags), "rb") as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (not windows and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))
                        or info.st_size > limit):
                    raise ValueError("Invalid private agent runtime settings file.")
                rows = json.loads(file.read(limit + 1))
        except FileNotFoundError:
            rows = []
        if not isinstance(rows, list) or len(rows) > max_custom():
            raise ValueError(f"Invalid saved agent runtime settings: at most {max_custom()} "
                             "custom runtimes are configured.")
        self.rows = {}
        for row in rows:
            clean = custom_row(row, existing=True)
            if clean["id"] in self.rows:
                raise ValueError("Duplicate saved agent runtime ID.")
            self.rows[clean["id"]] = clean

    def add(self, row):
        if len(self.rows) >= max_custom():
            raise InputError("This Control Room already has the maximum number of custom ACP "
                             f"runtimes ({max_custom()}).")
        rows = {**self.rows, row["id"]: row}
        payload = json.dumps(list(rows.values()), ensure_ascii=True).encode("ascii")
        if len(payload) > max_registry_bytes():
            raise InputError(f"The saved agent runtime settings are too large "
                             f"(limit {max_registry_bytes()} bytes).")
        fd, temp = mkstemp(prefix=".agent-runtimes-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.path)
            self.rows = rows
        finally:
            Path(temp).unlink(missing_ok=True)

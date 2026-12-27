"""Linux editing-agent boundary shared by native protocol adapters.

Every sandboxed agent runtime -- the native Codex adapter, the ACP runtimes and
the Oh My Pi bridges -- is built from the single :func:`sandbox_command`
chokepoint. Besides the OS libraries, the per-session profile and the workspace,
a runtime may be granted a small, declared list of *extra mounts*: specific
host directories made visible inside the sandbox, read-only by default.

The list is resolved *per workspace* from host-controlled configuration, so this
or that project can reach its own toolchain (a .NET SDK cache now, Godot, Rust
or Java later) without any project being named in code: the workspace is granted
exactly the directories its entry names, and nothing is mounted unless the
config names it. Because a workspace is bind-mounted read-write into the sandbox,
the config is read from a host path *outside* the workspace -- a file inside the
workspace would let a sandboxed agent grant itself mounts on a later turn.
"""

from contextlib import ExitStack
import json
import logging
import os
from hashlib import sha256
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys

from storage_authority import reserve_mounts

logger = logging.getLogger(__name__)

# The legacy/global extra-mounts list is deployment configuration, not code. It
# is read from a JSON file next to this module (or the path named by the
# environment variable) and is the ultimate fallback for runtimes that name no
# workspace.
EXTRA_MOUNTS_ENV = "CONTROL_ROOM_SANDBOX_MOUNTS"
EXTRA_MOUNTS_FILE = Path(__file__).with_name("sandbox_mounts.json")

# Per-workspace mounts are host-controlled configuration keyed by workspace id.
# The file lives under the private data root -- which no granted workspace may
# overlap (:mod:`workspaces`, :mod:`native_runtime`) -- or at the path named by
# the environment variable. Resolving it there instead of inside the workspace is
# what keeps a sandboxed agent from widening its own access on the next turn.
WORKSPACE_MOUNTS_ENV = "CONTROL_ROOM_WORKSPACE_MOUNTS"
WORKSPACE_MOUNTS_FILE = Path(__file__).with_name("workspace-mounts.json")
DEFAULT_WORKSPACE_KEY = "default"
WORKSPACE_ID_LENGTH = 24

_MOUNT_MODES = {"ro", "rw"}
_RESERVED_ENV = {"HOME", "PATH", "LANG"}


def extra_mounts_path():
    """Return the configured legacy extra-mounts file, honouring the env override."""
    configured = os.environ.get(EXTRA_MOUNTS_ENV, "").strip()
    return Path(configured).expanduser() if configured else EXTRA_MOUNTS_FILE


def workspace_mounts_path(data_root=None):
    """Return the per-workspace mounts file for a data root.

    Precedence: the ``CONTROL_ROOM_WORKSPACE_MOUNTS`` override, then the file
    under the given private data root, then the module-adjacent default (used by
    tests and any caller that has no data root). All three are host paths, never
    a path inside a workspace.
    """
    configured = os.environ.get(WORKSPACE_MOUNTS_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    if data_root is not None:
        return Path(data_root) / WORKSPACE_MOUNTS_FILE.name
    return WORKSPACE_MOUNTS_FILE


def workspace_id_for(path):
    """Return the Control Room workspace id for a granted directory.

    Mirrors ``Workspaces._grant`` in :mod:`workspaces`: the id is the first 24
    hex digits of ``sha256`` over the canonical path, so per-workspace config is
    keyed by the very identity the host recorded when it granted the directory.
    """
    return sha256(os.fsencode(Path(path).expanduser().resolve())).hexdigest()[:WORKSPACE_ID_LENGTH]


def _read_document(path):
    """Read a JSON config file, returning ``None`` when it is absent.

    A malformed file is a hard error so no runtime silently loses access it was
    told to have (fail-closed).
    """
    try:
        with Path(path).open(encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as error:
        raise RuntimeError(f"Unreadable sandbox mounts config: {path}") from error


def _mounts_of(document, where):
    entries = document.get("mounts", [])
    if not isinstance(entries, list):
        raise RuntimeError(f"Invalid sandbox mounts config: {where}")
    mounts = []
    for entry in entries:
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("source"), str)
                or not isinstance(entry.get("destination"), str)
                or entry.get("mode", "ro") not in _MOUNT_MODES):
            raise RuntimeError(f"Invalid sandbox mounts entry in {where}")
        mounts.append((entry["source"], entry["destination"], entry.get("mode", "ro")))
    return mounts


def _env_of(document, where):
    env = document.get("env", {})
    if (not isinstance(env, dict)
            or not all(isinstance(key, str) and isinstance(value, str) for key, value in env.items())
            or set(env) & _RESERVED_ENV):
        raise RuntimeError(f"Invalid sandbox mounts environment in {where}")
    return env


def _entry(document, where):
    """Validate one ``{mounts, env}`` map and return ``(mounts, env)``."""
    if not isinstance(document, dict):
        raise RuntimeError(f"Invalid sandbox mounts config: {where}")
    return _mounts_of(document, where), _env_of(document, where)


def load_extra_mounts(path=None):
    """Read the legacy/global extra-mounts config, returning ``(mounts, env)``.

    ``mounts`` is a list of ``(source, destination, mode)`` tuples where ``mode``
    is ``"ro"`` (default) or ``"rw"``; ``env`` maps sandbox environment variable
    names to values, used to redirect writable state (for example
    ``DOTNET_CLI_HOME`` or ``NUGET_PACKAGES``) into a sandbox-local directory
    instead of binding a real home directory read-write. This flat file format is
    the shared default and the fallback for the per-workspace mechanism.
    """
    config = Path(path) if path is not None else extra_mounts_path()
    document = _read_document(config)
    if document is None:
        return [], {}
    return _entry(document, config)


def resolve_mounts(workspace_id=None, *, data_root=None, path=None):
    """Resolve ``(mounts, env)`` for one workspace, least-privilege and fail-closed.

    Precedence, highest first:

    1. the per-workspace file entry keyed by ``workspace_id``;
    2. the ``default`` entry in the per-workspace file;
    3. the legacy global ``sandbox_mounts.json``.

    A per-workspace entry is self-contained: it *replaces* (never augments) the
    default, so a workspace is granted exactly the directories it names. An
    unknown workspace, or ``None``, yields the resolved default. The
    per-workspace file is read from the host path only -- never from inside the
    workspace -- so a sandboxed agent cannot grant itself mounts by writing a
    config file where it runs. ``path`` overrides the located file (used by
    tests); otherwise the file is located from ``data_root``/the environment.
    """
    config = workspace_mounts_path(data_root) if path is None else Path(path)
    document = _read_document(config)
    if document is not None and not isinstance(document, dict):
        raise RuntimeError(f"Invalid sandbox mounts config: {config}")
    if document is not None and DEFAULT_WORKSPACE_KEY in document:
        default = _entry(document[DEFAULT_WORKSPACE_KEY], config)
    else:
        default = load_extra_mounts()
    if not workspace_id:
        return default
    entry = document.get(workspace_id) if document is not None else None
    if entry is None:
        return default
    return _entry(entry, config)


DIRECT_HOST_RUNTIMES = frozenset({"opencode"})
# Windows local extension: Oh My Pi runs natively too (its ACP runtime and the
# per-card omp-card-* runtimes use the same executable and isolated profile).
def _direct_host_runtime(runtime_id):
    return (bool(runtime_id)
            and (runtime_id in DIRECT_HOST_RUNTIMES or runtime_id == "oh-my-pi"
                 or str(runtime_id).startswith("omp-card-")
                 or str(runtime_id).startswith("opencode-card-")))


def execution_mode(data_root=None, runtime_id=None, *, platform=None, bwrap=None):
    """Return how this host can launch an agent core.

    ``"confined"`` and ``"trusted"`` are the existing Linux Bubblewrap paths:
    trusted mode is the operator's explicit ``sandbox: false`` choice, still
    using Bubblewrap for filesystem mapping. ``"direct"`` is the no-Bubblewrap
    fallback, available only when the operator explicitly disabled the sandbox
    and the runtime is supported (:data:`DIRECT_HOST_RUNTIMES`). A sandboxed
    launch without Bubblewrap raises a platform-specific explanation instead.
    """
    from yolo import sandbox_enabled

    platform = sys.platform if platform is None else platform
    if platform == "linux":
        bwrap = shutil.which("bwrap") if bwrap is None else bwrap
    else:
        # Bubblewrap is a Linux tool; other platforms cannot use it even if a
        # similarly named executable happens to be present.
        bwrap = None
    confined = sandbox_enabled(data_root)
    if bwrap:
        return "confined" if confined else "trusted"
    if confined:
        if platform == "linux":
            raise RuntimeError(
                "Sandboxed agent runtimes require Linux Bubblewrap. Install Bubblewrap, "
                "or explicitly disable the sandbox in Settings to run a supported runtime directly on the host."
            )
        raise RuntimeError(
            "Sandboxed agent runtimes require Linux Bubblewrap and cannot run on this platform. "
            "Explicitly disable the sandbox in Settings to run a supported runtime directly on the host."
        )
    if not _direct_host_runtime(runtime_id):
        raise RuntimeError(
            "Direct host execution without Bubblewrap is supported only for OpenCode and Oh My Pi. "
            "This runtime is unavailable on this platform."
        )
    return "direct"


def direct_launch(profile, workspace, command, *, settings=(), env=None, platform=None):
    """Prepare a direct host launch without Bubblewrap.

    Used only for an explicitly sandbox-disabled, supported runtime. Copies
    declared settings into the private conversation profile instead of binding
    them, maps the profile/runtime/workspace paths for the host, and returns::

        {"argv": [...], "env": {...}, "cwd": "...", "paths": {...}}

    ``paths`` maps sandbox path names (``/profile/...``, ``/runtime/...`` and
    ``/workspace``) to their host paths so callers can rewrite protocol values
    such as an MCP stdio command or the ACP session working directory. The
    returned environment is inherited from the host so Windows system settings
    remain available, but HOME/USERPROFILE are private to the conversation and
    temporary files stay under the profile.
    """
    platform = sys.platform if platform is None else platform
    profile = Path(profile).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    runtime = profile / ".control-room-runtime"
    paths = {"/profile": str(profile)}

    for source, target in settings:
        if not isinstance(target, str):
            raise RuntimeError("Unsupported sandbox path for direct execution.")
        if target.startswith("/profile/"):
            relative = target[len("/profile/"):]
            destination = profile / relative
        elif target.startswith("/runtime/"):
            relative = target[len("/runtime/"):]
            destination = runtime / relative
        else:
            raise RuntimeError(f"Unsupported sandbox path for direct execution: {target}")
        parts = PurePosixPath(relative).parts
        if not parts or any(part in ("", ".", "..") for part in parts):
            raise RuntimeError(f"Unsafe direct execution settings path: {target}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            raise RuntimeError("Unsafe direct execution settings path.")
        shutil.copyfile(source, destination)
        paths[target] = str(destination)

    if workspace:
        cwd = Path(workspace).resolve()
        if not cwd.is_dir():
            raise RuntimeError("The granted workspace is not available.")
    else:
        cwd = profile / "workspace"
        cwd.mkdir(parents=True, exist_ok=True)
    paths["/workspace"] = str(cwd)

    binary = Path(command).resolve(strict=True)
    argv = [str(binary)]
    if platform == "win32" and binary.suffix.lower() in {".cmd", ".bat"}:
        # npm installs a .cmd shim on Windows; Popen cannot execute it directly.
        argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(binary)]

    environment = os.environ.copy()
    if env:
        environment.update({str(key): str(value) for key, value in env.items()})

    def rewrite(value):
        if value == "/profile":
            return paths["/profile"]
        if value == "/runtime":
            return str(runtime)
        if value in paths:
            return paths[value]
        if value.startswith("/profile/"):
            return str(profile / value[len("/profile/"):])
        if value.startswith("/runtime/"):
            return str(runtime / value[len("/runtime/"):])
        return value

    for key, value in list(environment.items()):
        if isinstance(value, str):
            environment[key] = rewrite(value)

    environment["HOME"] = str(profile)
    environment["USERPROFILE"] = str(profile)
    environment["XDG_CONFIG_HOME"] = str(profile / ".config")
    environment["XDG_DATA_HOME"] = str(profile / ".local" / "share")
    environment["XDG_CACHE_HOME"] = str(profile / ".cache")
    environment["XDG_STATE_HOME"] = str(profile / ".local" / "state")
    environment["PATH"] = os.environ.get("PATH", "")
    if platform == "win32":
        drive, tail = os.path.splitdrive(str(profile))
        environment["HOMEDRIVE"] = drive
        environment["HOMEPATH"] = tail
    scratch = profile / "ide-tmp"
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    if scratch.is_symlink():
        raise RuntimeError("Unsafe IDE scratch directory.")
    environment["TEMP"] = environment["TMP"] = environment["TMPDIR"] = str(scratch)
    return {"argv": argv, "env": environment, "cwd": str(cwd), "paths": paths}


def sandbox_command(profile, workspace, command, target, *, settings=(),
                    workspace_id=None, data_root=None, readonly=False):
    bwrap = shutil.which("bwrap")
    if sys.platform != "linux" or not bwrap:
        raise RuntimeError("Confined agent runtimes require Linux Bubblewrap.")
    if workspace_id is None and workspace:
        workspace_id = workspace_id_for(workspace)
    mounts, environment = resolve_mounts(workspace_id, data_root=data_root)
    reserve_mounts(data_root, mounts)
    # Profile identity follows the visible conversation across fresh runtime
    # threads. Resolve the link *inside* the sandbox, never bind a nested
    # agent-writable path from the host. Non-workspace jobs stay ephemeral.
    temp = ["--tmpfs", "/tmp"]
    if workspace:
        scratch = Path(profile) / "ide-tmp"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        if scratch.is_symlink():
            raise RuntimeError("Unsafe IDE scratch directory.")
        temp = ["--symlink", "/profile/ide-tmp", "/tmp"]
    args = [bwrap, "--unshare-all", "--share-net", "--die-with-parent",
            "--new-session", "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev", *temp]
    for directory in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share", "/etc/ssl",
                      "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf"):
        args.extend(("--ro-bind-try", directory, directory))
    for name in ("bin", "lib", "lib64"):
        args.extend(("--symlink", f"usr/{name}", f"/{name}"))
    args.extend(("--bind", str(profile), "/profile"))
    if workspace:
        # A read-only grant binds the workspace read-only: the boundary, not
        # prompt text, is what refuses a write the grant never gave.
        args.extend(("--ro-bind" if readonly else "--bind", workspace, "/workspace"))
    else:
        args.extend(("--tmpfs", "/workspace"))
    for source, destination in settings:
        args.extend(("--ro-bind", str(source), destination))
    # Declared extra mounts for this workspace. Read-only unless the config
    # explicitly asks for a writable mount.
    for source, destination, mode in mounts:
        args.extend(("--bind" if mode == "rw" and not readonly else "--ro-bind", source, destination))
    for key, value in environment.items():
        args.extend(("--setenv", key, value))
    args.extend(("--ro-bind", str(Path(command).resolve(strict=True)), target, "--chdir", "/workspace", "--", target))
    return args


def session_environment(environ=None, *, uid=None, is_socket=None):
    """The user-session environment a native launch needs.

    A mind's own agentic execution runs natively, under the operator's account,
    so a native turn needs the same session runtime the operator's own shell has:
    ``systemctl --user`` resolves through ``XDG_RUNTIME_DIR`` and
    ``DBUS_SESSION_BUS_ADDRESS``. The values this process was started with are
    preferred; otherwise the runtime directory is derived from the account and
    the bus socket is named only when it exists. Only these variables are added
    -- never the whole service environment."""
    source = os.environ if environ is None else environ
    runtime = (source.get("XDG_RUNTIME_DIR") or "").strip()
    if not runtime:
        runtime = f"/run/user/{os.getuid() if uid is None else uid}"
    environment = {"XDG_RUNTIME_DIR": runtime}
    bus = (source.get("DBUS_SESSION_BUS_ADDRESS") or "").strip()
    if not bus:
        socket = os.path.join(runtime, "bus")
        exists = os.path.exists if is_socket is None else is_socket
        if exists(socket):
            bus = f"unix:path={socket}"
    if bus:
        environment["DBUS_SESSION_BUS_ADDRESS"] = bus
    return environment


def native_allowed(settings, profile, workspace):
    """Called after host workspace and checkpoint validation.

    Native execution means native execution: with the operator's install-wide
    sandbox setting off, every writable IDE turn on a host-granted workspace
    runs under the operator's own session (see :func:`session_environment`)
    instead of a confined profile. A conversation is never native -- its grant
    is its authority -- and a turn with no workspace stays confined."""
    return (sys.platform == "linux" and profile == "ide" and bool(workspace)
            and os.access(workspace, os.W_OK | os.X_OK)
            and settings["sandbox"] is False)


class NativeLaunch(ExitStack):
    """Translate declared runtime resources and own temporary profile files for one process."""

    def __init__(self, profile, workspace, settings, *, workspace_id=None, data_root=None):
        super().__init__()
        self.profile = Path(profile)
        self.cwd = str(workspace)
        mounts, self.environment = resolve_mounts(workspace_id or workspace_id_for(workspace), data_root=data_root)
        # Toolchain aliases translate path arguments and environment values only.
        # Only sandbox_command grants filesystem access and reserves mount sources.
        self.paths = {}
        for source, target, _ in mounts:
            resolved = self._resolve_optional(source)
            if resolved is not None:
                self.paths[target] = resolved
        self.paths.update({"/workspace": self.cwd, "/profile": str(profile)})
        self.settings = []
        for source, target in settings:
            if target.startswith("/profile/"):
                self.settings.append((Path(source), Path(target).relative_to("/profile")))
            else:
                resolved = self._resolve_optional(source)
                if resolved is not None:
                    self.paths[target] = resolved

    @staticmethod
    def _resolve_optional(source):
        """Resolve a declared mount source, or return ``None`` when it is absent.

        Host configuration may name a toolchain cache that has since been
        removed; a missing source drops only its own alias instead of failing
        every native launch."""
        try:
            return str(Path(source).resolve(strict=True))
        except OSError:
            logger.warning("Sandbox mount source is missing; skipping alias: %s", source)
            return None

    def argument(self, value):
        option, equal, operand = value.partition("=")
        if equal and option.startswith("-"):
            return option + equal + self.path(operand)
        return self.path(value)

    def path(self, value):
        if not value.startswith("/"):
            return value
        path = Path(value)
        for prefix in (path, *path.parents):
            if str(prefix) in self.paths:
                suffix = path.relative_to(prefix)
                if ".." in suffix.parts:
                    raise ValueError("Invalid runtime resource path.")
                return str(Path(self.paths[str(prefix)]) / suffix)
        if path.parts[1:2] in (("runtime",), ("agent",), ("codex",)):
            raise ValueError("Missing native runtime resource.")
        return value

    def prepare(self, env):
        if not self.cwd or Path(self.cwd).resolve(strict=True) != Path(self.cwd):
            raise ValueError("Native execution requires a canonical workspace.")
        if self.profile.resolve(strict=True) != self.profile:
            raise ValueError("Unsafe agent profile.")
        scratch = self.profile / "ide-tmp"
        scratch.mkdir(mode=0o700, exist_ok=True)
        if scratch.is_symlink():
            raise ValueError("Unsafe IDE scratch directory.")
        for key in ("CODEX_HOME", "OMP_ACP_RUNTIME_COMMAND", "HERMES_RUNTIME_DIR"):
            if key in env:
                env[key] = self.path(env[key])
        env.update({key: self.path(value) for key, value in self.environment.items()})
        env.update(HOME=str(self.profile), TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch))
        for source, relative in self.settings:
            self._stage(source, relative)

    def _stage(self, source, relative):
        # Keep directory descriptors open through cleanup. A renamed directory
        # or substituted symlink must never redirect a credential write/unlink.
        if not relative.parts or ".." in relative.parts:
            raise ValueError("Invalid native profile destination.")
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        parent = os.open(self.profile, flags)
        self.callback(os.close, parent)
        for part in relative.parts[:-1]:
            try:
                os.mkdir(part, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            parent = os.open(part, flags, dir_fd=parent)
            self.callback(os.close, parent)
        name = relative.name
        try:
            old = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            # Bubblewrap can leave empty mount points. Never overwrite runtime state.
            if old.st_size or old.st_nlink != 1 or not stat.S_ISREG(old.st_mode):
                raise ValueError(f"Native profile destination is occupied: {relative}")
            os.unlink(name, dir_fd=parent)
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        self.callback(_remove_staged, parent, name)
        with os.fdopen(fd, "wb") as dest, source.open("rb") as src:
            shutil.copyfileobj(src, dest)


def _remove_staged(parent, name):
    try:
        os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass

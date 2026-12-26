"""Files in directories the operator explicitly granted when starting Control Room."""

from contextlib import contextmanager
import errno
from hashlib import sha256
import json
import os
import sys
from pathlib import Path
import stat
from tempfile import mkstemp
from threading import RLock
from uuid import uuid4

from memories import InputError


MAX_FILE = 256 * 1024
MAX_FILE_ENV = "CONTROL_ROOM_WORKSPACE_MAX_FILE"
MAX_SEARCH_ENTRIES = 20_000


def max_file():
    """The editor's per-file byte cap: ``CONTROL_ROOM_WORKSPACE_MAX_FILE`` or the default."""
    try:
        value = int(os.environ.get(MAX_FILE_ENV, ""))
    except (TypeError, ValueError):
        return MAX_FILE
    return value if value > 0 else MAX_FILE


def _cap_label(size):
    if size >= 1024 and size % 1024 == 0:
        return f"{size // 1024} KiB"
    return f"{size} bytes"


def parts(path, allow_empty=False):
    if allow_empty and path == "":
        return []
    if not isinstance(path, str) or len(path) > 4096 or "\\" in path or "\x00" in path:
        raise InputError("Invalid workspace path.")
    names = path.split("/")
    if any(not name for name in names):
        raise InputError("Invalid workspace path.")
    return names


def read_bytes(fd):
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise InputError("Choose a regular text file.")
    cap = max_file()
    with os.fdopen(fd, "rb", closefd=False) as file:
        raw = file.read(cap + 1)
    if len(raw) > cap or b"\0" in raw:
        raise InputError(f"The editor supports text files up to {_cap_label(cap)}.")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as error:
        raise InputError("The editor supports UTF-8 text.") from error
    return text, sha256(raw).hexdigest()


_WINDOWS = sys.platform == "win32"
DIR_FLAGS = os.O_RDONLY if _WINDOWS else (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
FILE_FLAGS = (os.O_RDONLY | getattr(os, "O_BINARY", 0)) if _WINDOWS else (
    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)


def _open_leaf(parent, name):
    """Open one file below a verified directory without following a symlink."""
    path = Path(parent) / name
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(path))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "Not a regular file", str(path))
    return os.open(path, FILE_FLAGS)


def resolve_root(raw, protected_roots=()):
    """Validate one operator-granted directory and return its canonical path and identity."""
    given = Path(raw).expanduser().absolute()
    path = given.resolve(strict=True)
    if path != given or not path.is_dir() or path == Path.home() or path.parent == path:
        raise ValueError("Grant a specific directory using its canonical path.")
    for protected in protected_roots:
        protected = Path(protected).resolve()
        if path.is_relative_to(protected) or protected.is_relative_to(path):
            raise ValueError("A workspace cannot overlap memory data or Mycelium source.")
    info = path.stat()
    return path, info.st_dev, info.st_ino


def browse(path=None):
    """List the folders inside one directory so the operator can reach a repository to grant."""
    start = Path.home() if path in (None, "") else Path(path).expanduser()
    try:
        directory = start.resolve(strict=True)
    except OSError as error:
        raise InputError("That folder is not available.") from error
    if not directory.is_dir():
        raise InputError("Choose a folder.")
    entries = []
    try:
        with os.scandir(directory) as scan:
            for entry in scan:
                try:
                    if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                entries.append({"name": entry.name, "path": str(directory / entry.name)})
    except OSError as error:
        raise InputError("That folder is not readable.") from error
    entries.sort(key=lambda row: row["name"].casefold())
    parent = directory.parent
    return {
        "path": str(directory),
        "parent": str(parent) if parent != directory else None,
        "home": str(Path.home()),
        "entries": entries,
    }


class Workspaces:
    def __init__(self, paths, protected_roots=(), store=None):
        self.roots = {}
        self.lock = RLock()
        self.protected_roots = tuple(protected_roots)
        self.mount_sources = set()
        self.store = Path(store) if store is not None else None
        for raw in [*paths, *self._load()]:
            try:
                self._grant(raw)
            except (OSError, ValueError):
                continue  # A saved folder moved or vanished; skip it.

    def _load(self):
        if self.store is None:
            return []
        try:
            if _WINDOWS:
                if stat.S_ISLNK(os.lstat(self.store).st_mode):
                    raise ValueError()
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            else:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self.store, flags), "rb") as file:
                info = os.fstat(file.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (not _WINDOWS and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
                    raise ValueError()
                data = json.loads(file.read(64_001))
        except FileNotFoundError:
            return []
        except (OSError, ValueError, RecursionError):
            raise InputError("Could not read the saved workspace list.") from None
        paths = data.get("paths") if isinstance(data, dict) else None
        if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
            raise InputError("The saved workspace list is invalid.")
        return paths

    def _persist(self):
        if self.store is None:
            return
        paths = sorted({str(path) for path, _, _ in self.roots.values()})
        file_path = None
        try:
            fd, file_path = mkstemp(prefix=".workspaces-", dir=self.store.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"version": 1, "paths": paths}, file, ensure_ascii=True, separators=(",", ":"))
                file.flush()
                os.fsync(file.fileno())
            os.chmod(file_path, 0o600)
            os.replace(file_path, self.store)
        except (OSError, ValueError):
            raise InputError("Could not save the workspace list.") from None
        finally:
            if file_path is not None:
                Path(file_path).unlink(missing_ok=True)

    def protect(self, paths, *, dry_run=False):
        """Reserve live, archive and backup trees atomically with new grants."""
        with self.lock:
            protected = tuple(Path(path).resolve() for path in paths)
            for path in self.mount_sources.union(path for path, _, _ in self.roots.values()):
                if any(path.is_relative_to(base) or base.is_relative_to(path) for base in protected):
                    raise InputError("Storage cannot overlap an existing workspace grant.")
            if not dry_run:
                self.protected_roots = tuple(dict.fromkeys((*self.protected_roots, *protected)))

    def reserve_mounts(self, sources):
        """Keep granted mount sources reserved until all host sessions end."""
        with self.lock:
            paths = {Path(raw).expanduser().resolve() for raw in sources}
            for path in paths:
                if any(path.is_relative_to(base) or Path(base).is_relative_to(path)
                       for base in self.protected_roots):
                    raise InputError("An agent mount cannot overlap protected storage.")
            self.mount_sources.update(paths)

    def _grant(self, raw):
        path, dev, ino = resolve_root(raw, self.protected_roots)
        key = sha256(os.fsencode(path)).hexdigest()[:24]
        self.roots[key] = (path, dev, ino)
        return key

    def add(self, raw):
        """Grant and register one more workspace directory while Control Room is running."""
        if not isinstance(raw, str) or not raw.strip():
            raise InputError("Enter a folder path.")
        if len(raw) > 4096 or "\x00" in raw:
            raise InputError("Invalid folder path.")
        with self.lock:
            try:
                key = self._grant(raw)
            except FileNotFoundError as error:
                raise InputError("That folder does not exist.") from error
            except NotADirectoryError as error:
                raise InputError("Choose a folder, not a file.") from error
            except PermissionError as error:
                raise InputError("That folder is not readable.") from error
            except OSError as error:
                raise InputError("That folder could not be added.") from error
            except ValueError as error:
                raise InputError(str(error)) from error
            entry = next(row for row in self.list() if row["id"] == key)
            self._persist()
        return {"workspace": entry, "workspaces": self.list()}

    def list(self):
        return [
            {"id": key, "name": path.name}
            for key, (path, _, _) in self.roots.items()
        ]

    def root(self, key):
        path, dev, ino = self.roots[key]
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or path.resolve() != path or (info.st_dev, info.st_ino) != (dev, ino):
            raise InputError("Workspace changed on disk. Restart to grant the new directory.")
        return path

    @contextmanager
    def directory(self, key, names):
        if _WINDOWS:
            path = self.root(key)
            for name in names:
                path = path / name
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode):
                    raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(path))
                if not stat.S_ISDIR(info.st_mode):
                    raise OSError(errno.ENOTDIR, "Not a directory", str(path))
            yield path
            return
        fd = os.open(self.root(key), DIR_FLAGS)
        try:
            start = os.fstat(fd)
            if (start.st_dev, start.st_ino) != self.roots[key][1:]:
                raise InputError("Workspace changed on disk.")
            for name in names:
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def attachment_image(self, key, name):
        import re
        if not re.fullmatch(r"[a-f0-9]{32}-[A-Za-z0-9._ -]{1,200}", name):
            raise KeyError(name)
        try:
            with self.directory(key, (".control-room", "attachments")) as parent:
                if _WINDOWS:
                    fd = _open_leaf(parent, name)
                else:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise KeyError(name)
                    data = stream.read(3 * 1024 * 1024 + 1)
        except OSError as error:
            raise KeyError(name) from error
        if len(data) > 3 * 1024 * 1024:
            raise KeyError(name)
        for magic, mime in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                            (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif")):
            if data.startswith(magic):
                return data, mime
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return data, "image/webp"
        raise KeyError(name)

    def files(self, key, path=""):
        rows = []
        with self.directory(key, parts(path, allow_empty=True)) as parent, os.scandir(parent) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                if is_dir or entry.is_file(follow_symlinks=False):
                    rows.append({"name": entry.name, "path": "/".join(filter(None, [path, entry.name])),
                                 "directory": is_dir})
        return sorted(rows, key=lambda row: (not row["directory"], row["name"].casefold()))

    def search(self, key, query):
        if not isinstance(query, str) or not query.strip() or len(query) > 256:
            raise InputError("Enter a filename to search for.")
        needle = query.strip().casefold()
        found, pending, examined = [], [""], 0
        while pending and examined < MAX_SEARCH_ENTRIES and len(found) < 100:
            for row in self.files(key, pending.pop()):
                examined += 1
                if row["directory"]:
                    pending.append(row["path"])
                elif needle in row["path"].casefold():
                    found.append(row)
                if examined >= MAX_SEARCH_ENTRIES or len(found) >= 100:
                    break
        return found

    def read(self, key, path):
        names = parts(path)
        with self.directory(key, names[:-1]) as parent:
            if _WINDOWS:
                fd = _open_leaf(parent, names[-1])
            else:
                fd = os.open(names[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                text, revision = read_bytes(fd)
            finally:
                os.close(fd)
        return {"path": path, "text": text, "revision": revision}

    def save(self, key, path, text, revision):
        if not isinstance(revision, str) or len(revision) != 64:
            raise InputError("Saving requires the revision read from disk.")
        return self._write(key, path, text, revision)

    def create(self, key, path, text):
        return self._write(key, path, text, None)

    def _write(self, key, path, text, revision):
        names = parts(path)
        if not isinstance(text, str) or "\0" in text:
            raise InputError("Enter UTF-8 text.")
        raw = text.encode("utf-8")
        cap = max_file()
        if len(raw) > cap:
            raise InputError(f"The editor supports text files up to {_cap_label(cap)}.")
        leaf = names[-1]
        with self.lock, self.directory(key, names[:-1]) as parent:
            mode = 0o600
            if revision is not None:
                if _WINDOWS:
                    fd = _open_leaf(parent, leaf)
                else:
                    fd = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    _, current = read_bytes(fd)
                    if current != revision:
                        raise FileExistsError("File changed on disk. Compare or reload before saving.")
                    mode = stat.S_IMODE(os.fstat(fd).st_mode) & 0o777
                finally:
                    os.close(fd)
            temp = ".control-room-save-" + uuid4().hex
            if _WINDOWS:
                temp_path, leaf_path = parent / temp, parent / leaf
                fd = os.open(temp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
                try:
                    with os.fdopen(fd, "wb") as file:
                        file.write(raw)
                        file.flush()
                        os.fsync(file.fileno())
                    os.chmod(temp_path, mode)
                    if revision is None:
                        os.link(temp_path, leaf_path)
                    else:
                        os.replace(temp_path, leaf_path)
                finally:
                    try:
                        temp_path.unlink()
                    except FileNotFoundError:
                        pass
            else:
                fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
                try:
                    with os.fdopen(fd, "wb") as file:
                        file.write(raw)
                        file.flush()
                        os.fchmod(file.fileno(), mode)
                        os.fsync(file.fileno())
                    if revision is None:
                        os.link(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    else:
                        os.replace(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
                finally:
                    try:
                        os.unlink(temp, dir_fd=parent)
                    except FileNotFoundError:
                        pass
        return {"path": path, "revision": sha256(raw).hexdigest()}

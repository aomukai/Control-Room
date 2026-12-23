"""One process lease and one lifecycle barrier per installation.

Order: lease, lifecycle barrier, workspace registry, catalog, store. Never
upgrade a reader to a writer. Nested reads and exclusive substeps are allowed.
"""
from contextlib import contextmanager
from functools import wraps
import os
import stat
from pathlib import Path
import threading
from weakref import WeakValueDictionary, finalize


def identity(path):
    info = path.stat(follow_symlinks=False)
    if (stat.S_ISLNK(info.st_mode) or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Storage requires a stable, real filesystem object.")
    return (info.st_dev, info.st_ino)


class Barrier:
    def __init__(self):
        self.condition = threading.Condition()
        self.readers = set()
        self.writer = None
        self.waiting = 0

    @contextmanager
    def enter(self, exclusive):
        thread = threading.get_ident()
        with self.condition:
            nested = self.writer == thread or thread in self.readers
            if exclusive and thread in self.readers:
                raise ValueError("Cannot change storage during a store read.")
            if not nested:
                if exclusive:
                    self.waiting += 1
                    try:
                        self.condition.wait_for(lambda: self.writer is None and not self.readers)
                        self.writer = thread
                    finally:
                        self.waiting -= 1
                else:
                    self.condition.wait_for(lambda: self.writer is None and not self.waiting)
                    self.readers.add(thread)
        try:
            yield
        finally:
            if not nested:
                with self.condition:
                    if exclusive:
                        self.writer = None
                    else:
                        self.readers.remove(thread)
                    self.condition.notify_all()


class Authority:
    def __init__(self, root):
        self.pid = os.getpid()
        self.root = root
        self.directory = identity(root)
        self.barrier = Barrier()
        self.workspaces = None
        self.host = threading.Lock()
        self.scheduler = threading.Lock()
        self.lock = root / "personal-host.lock"
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        if self.lock.is_symlink():
            raise ValueError("Invalid storage lock.")
        handle = os.fdopen(os.open(self.lock, flags, 0o600), "r+b")
        try:
            info = os.fstat(handle.fileno())
            if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
                raise ValueError("Invalid storage lock.")
            self.file_id = (info.st_dev, info.st_ino)
            if os.name == "nt":
                import msvcrt
                if not info.st_size:
                    handle.write(b"\0")
                    handle.flush()
                    handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.check()
        except BaseException as error:
            handle.close()
            if isinstance(error, OSError):
                raise ValueError("Control Room cannot acquire exclusive storage ownership.") from error
            raise
        self.handle = handle
        finalize(self, handle.close)

    def check(self):
        if (os.getpid() != self.pid or self.root.resolve() != self.root
                or identity(self.root) != self.directory or identity(self.lock) != self.file_id):
            raise ValueError("Storage ownership changed. Reopen the original installation.")


_owners = WeakValueDictionary()
_mutex = threading.Lock()


def acquire(root):
    with _mutex:
        owner = _owners.get(root)
        if owner is None or owner.pid != os.getpid():
            owner = Authority(root)
            _owners[root] = owner
        owner.check()
        return owner


class HostLease:
    """One capture worker per process, sharing the installation's OS lock."""
    def __init__(self, root):
        self.owner = acquire(root)
        if not self.owner.host.acquire(blocking=False):
            raise ValueError("Control Room is already using this data directory.")
        self.close = finalize(self, self.owner.host.release)


def coordinated(function):
    @wraps(function)
    def run(self, *args, **kwargs):
        with self.operation():
            return function(self, *args, **kwargs)
    return run


def reading(function):
    @wraps(function)
    def run(self, *args, **kwargs):
        with self.operation(exclusive=False):
            return function(self, *args, **kwargs)
    return run


def reserve_mounts(data_root, mounts):
    """Check additional agent grants against the same live host registry.

    The owner is found by the data directory's real `(st_dev, st_ino)` identity
    and the caller's path must canonicalise to the owner's own root, so a
    symlinked or aliased data root can no longer slip past the overlap guard by
    spelling its path differently (A1). A data root this process never opened is
    refused rather than silently skipping the guard.
    """
    if data_root is None or not mounts:
        return
    candidate = Path(data_root).expanduser()
    try:
        key = identity(candidate)
        canonical = candidate.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("The agent mount owner's data directory is not a real, stable path.") from error
    with _mutex:
        owner = next((item for item in _owners.values() if item.directory == key), None)
        matches = owner is not None and canonical == owner.root
    if not matches:
        raise ValueError("Control Room cannot verify the agent mount owner; open the installation first.")
    if owner.workspaces is not None:
        owner.check()
        owner.workspaces.reserve_mounts(source for source, _, _ in mounts)


@contextmanager
def activity(library, scope=None):
    """Hold the shared gate across multi-database work, including receipts."""
    if not hasattr(type(library), "operation"):  # Standalone clients without managed storage.
        yield
        return
    with library.operation(exclusive=False):
        if scope is not None:
            library.require_volume(scope)
        yield

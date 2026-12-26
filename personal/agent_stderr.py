"""Temporary per-turn stderr capture for launched agents.

Added 2026-12-26 while investigating why an OMP ACP agent ended mid-turn
("The runtime connection closed." raised by _AppServer.receive) with no
trace: the child's stderr was subprocess.DEVNULL, so whatever the agent said
before dying was lost. Every launch can now drain its stderr into a per-turn
log under <data_root>/agent-logs/<runtime>/<conversation>/. The tree sits
outside conversation profiles on purpose, so cleanup.clean_profile never
removes a trace while it is still being diagnosed.

The launch's exit status — code or signal — is appended to the same log when
the process dies: a silent graceful exit, what Dec-26 looked like, leaves no
stderr trace that could explain it.

Retention (defaults chosen for this investigation; adjustable):
- files older than MAX_AGE_SECONDS (24 h) are pruned by mtime at every
  capture start;
- each file stops growing at MAX_BYTES (2 MiB); the drain thread keeps
  reading so a chatty agent never blocks on a full pipe, it just stops
  appending.

TODO.md tracks removal once the Dec-26 termination cause is settled."""

import os
import signal
import time
from pathlib import Path

MAX_AGE_SECONDS = 24 * 60 * 60
MAX_BYTES = 2 * 1024 * 1024


def capture(data_root, runtime, conversation):
    """A fresh per-turn stderr log path under <data_root>/agent-logs.

    Prunes the tree first (age-based, bottom-up, tolerant of any OSError),
    creates the per-conversation directory and returns a unique path; the
    caller opens it when the agent launches."""
    root = Path(data_root) / "agent-logs"
    _prune(root, time.time() - MAX_AGE_SECONDS)
    directory = root / str(runtime) / str(conversation)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{time.time_ns()}.{os.getpid()}.log"


def _prune(root, cutoff):
    """Remove files older than the cutoff bottom-up, then empty directories."""
    for dirpath, _, filenames in os.walk(root, topdown=False):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


def drain(stream, fd, limit=MAX_BYTES):
    """Copy a runtime's stderr into an open log fd until the stream closes.

    Raw writes reach the file immediately, so the trace survives even an
    agent killed by signal; past ``limit`` bytes the reads continue but the
    appends stop."""
    written = 0
    with stream:
        while True:
            try:
                chunk = stream.read(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            take = min(len(chunk), limit - written)
            if take > 0:
                view = memoryview(chunk)[:take]
                while view:
                    view = view[os.write(fd, view):]
                written += take
    try:
        os.close(fd)
    except OSError:
        pass


def record_exit(process, path):
    """Append the launch's exit status to its turn log once the process dies.

    Stderr shows what an agent said before it ended; the exit status shows how
    it ended: a graceful self-exit (0), a signal from outside (-N) or an error
    exit — which stderr alone cannot distinguish when the agent ends silently,
    as the Dec-26 termination did. ``process.wait()`` is safe next to
    _AppServer.close()'s own waits (CPython serialises reaping; both observe
    the same code). Trailing stderr bytes still in the pipe may be appended
    after this line; harmless for a diagnostic trace."""
    try:
        rc = process.wait()
    except OSError:
        return
    if rc < 0:
        try:
            detail = f"signal {signal.Signals(-rc).name} ({rc})"
        except ValueError:
            detail = f"signal {-rc}"
    else:
        detail = f"exit code {rc}"
    line = f"[control-room] agent ended: {detail} at {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except OSError:
        pass
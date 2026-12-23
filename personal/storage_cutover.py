"""Detached cutover: stop the host, move the Mycelium root, start it again.

Run as `python -m storage_cutover --run` in the foreground, or `--detach` to hand
the same work to a transient systemd user unit (or, without a user bus, a
detached child) so it survives the host stopping itself. The operation record is
written into the catalog before the host is stopped and advanced after every
step, so the browser can poll `GET /api/storage/operation` across the stretch in
which no live host answers (contract §5.3).

`storage_migration` owns the store bytes; this module only sequences the
out-of-band service steps around them. It never leaves the host stopped: any
failure is recorded with the restart command, the service is started again, and
the report is returned rather than raised.
"""
import argparse
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from memories import Library
import storage_operations as operations

DEFAULT_SERVICE = "control-room"
DETACHED_UNIT = "cr-mycelium-cutover"
STEPS = ("stop", "relocate", "migrate", "start")
DEFAULT_TIMEOUT = 120.0
OWNERSHIP_ERROR = "exclusive storage ownership"
MODULE_DIRECTORY = Path(__file__).resolve().parent
CGROUP = Path("/proc/self/cgroup")
MANAGER_UNIT = re.compile(r"^user@\d+\.service$")


@lru_cache(maxsize=8)
def _unit_from_cgroup(text):
    """The deepest non-manager `.service` component of one cgroup text, or None."""
    for line in text.splitlines():
        for component in reversed(line.split("/")):
            if component.endswith(".service") and not MANAGER_UNIT.match(component):
                return component[: -len(".service")]
    return None


def unit_name():
    """The systemd user unit this process runs under, or None outside systemd.

    The detached cutover stops and starts the host it is moving, so it must name
    the very unit that owns this process instead of a guessed default. A
    foreground session — a terminal scope, or no systemd at all — reports None,
    and callers must then decline to claim the host restarts itself."""
    try:
        text = CGROUP.read_text(encoding="utf-8")
    except OSError:
        return None
    return _unit_from_cgroup(text)


def service_argv(service, action):
    """The `systemctl --user` command for one service action."""
    return ["systemctl", "--user", action, service or DEFAULT_SERVICE]


def service_command(service, action, timeout=None):
    """Run one service action, or nothing when the cutover manages no service.

    An in-process cutover passes no service and must not touch the unit; the
    detached one manages it and fails loudly if `systemctl` does."""
    if not service:
        return []
    argv = service_argv(service, action)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()
                           or f"The service command {' '.join(argv)} failed.")
    return argv


def _catalog(data_root):
    """Open the installation catalog directly, before any host is running."""
    path = Path(os.path.abspath(data_root)) / "control-room.sqlite3"
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
    db.execute("PRAGMA busy_timeout=30000")
    return db


def _open(data_root, source, *, clock, deadline, interval=0.05):
    """Open the installation, waiting out the host this cutover just stopped.

    A stopped service releases its storage lease after a short shutdown, so the
    open is retried while the only obstacle is that lease, doubling the delay up
    to half a second, until the deadline. Every other failure is raised at once."""
    while True:
        try:
            return Library(data_root, source)
        except ValueError as error:
            if OWNERSHIP_ERROR not in str(error) or clock() >= deadline:
                raise
        time.sleep(interval)
        interval = min(interval * 2, 0.5)


def _scopes(library, scopes):
    """The minds to migrate: the named ones, or every mind still in the flat layout."""
    if scopes:
        return list(scopes)
    return [row["id"] for row in library.storage_minds() if row["layout"] == "legacy"]


def run(data_root, source, target, *, scopes=None, migrate=False, service=None,
        timeout=DEFAULT_TIMEOUT, clock=time.monotonic, checkpoint=None):
    """Stop, move and restart one installation's Mycelium root, durably.

    The operation and each step are recorded in the catalog, so the progress
    survives the window in which the host is stopped. Never raises: a failure is
    recorded, the service is started again, and the report names the restart
    command for the operator."""
    step = checkpoint or (lambda name: None)
    deadline = clock() + float(timeout)
    db = None
    try:
        db = _catalog(data_root)
        operations.begin(db, "cutover", target=str(target), steps=STEPS)
        db.commit()
        service_command(service, "stop", timeout=timeout)
        with db:
            operations.step(db, "stop", state="done")
        step("cutover-stop")
        library = _open(data_root, source, clock=clock, deadline=deadline)
        # The root moves first, so a migration writes its manifest directly into
        # the new root instead of copying it there afterwards. A migration needs
        # a configured independent root, which is exactly what this switch is.
        library.set_mycelium_root(str(target))
        with db:
            operations.step(db, "relocate", state="done")
        step("cutover-relocate")
        if migrate:
            for scope in _scopes(library, scopes):
                library.migrate_mind(scope, confirm=True)
            with db:
                operations.step(db, "migrate", state="done")
            step("cutover-migrate")
        service_command(service, "start", timeout=timeout)
        with db:
            operations.step(db, "start", state="done")
            operations.finish(db, state="done")
        return {"state": "done", "changed": True, "operation": "cutover",
                "dataRoot": str(data_root), "target": str(target),
                "scopes": list(scopes or ()), "migrate": bool(migrate)}
    except Exception as error:  # noqa: BLE001 - recorded, never raised
        message = str(error) or type(error).__name__
        restart = {"reason": message, "unit": service or DEFAULT_SERVICE,
                   "argv": service_argv(service or DEFAULT_SERVICE, "start")}
        try:
            service_command(service, "start", timeout=timeout)
        except Exception:  # noqa: BLE001 - the restart command is in the report
            pass
        if db is not None:
            try:
                with db:
                    operations.finish(db, state="failed", error=message, restart=restart)
            except Exception:  # noqa: BLE001 - the record is best effort
                pass
        return {"state": "failed", "changed": False, "operation": "cutover",
                "dataRoot": str(data_root), "target": str(target),
                "error": message, "restart": restart}
    finally:
        if db is not None:
            db.close()


def detach(argv, *, data_root):
    """Hand the cutover to a process that outlives the host it stops.

    Prefers a transient systemd user unit, so the operator can see and stop it;
    without `systemd-run` or a user bus it falls back to a detached child with
    its own session and a log file the report names. `--detach` becomes `--run`
    so the child performs the work instead of detaching again.

    The transient unit starts with the manager's environment and working
    directory, not the caller's, so the module directory is passed explicitly:
    without it the unit cannot import `storage_cutover` and the cutover would
    silently never run."""
    argv = ["--run" if item == "--detach" else item for item in argv]
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if shutil.which("systemd-run") and Path(runtime, "bus").is_socket():
        result = subprocess.run(["systemd-run", "--user", "--unit", DETACHED_UNIT, "--collect",
                                 f"--working-directory={MODULE_DIRECTORY}",
                                 f"--setenv=PYTHONPATH={MODULE_DIRECTORY}", *argv],
                                capture_output=True, text=True)
        if result.returncode == 0:
            return {"started": True, "unit": DETACHED_UNIT, "dataRoot": str(data_root),
                    "argv": argv}
        detail = (result.stderr or result.stdout).strip() or "systemd-run failed."
    else:
        detail = "systemd-run or the user bus is unavailable."
    handle, log = tempfile.mkstemp(prefix="control-room-cutover-", suffix=".log")
    environment = dict(os.environ, PYTHONPATH=str(MODULE_DIRECTORY))
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=handle,
                                   stderr=subprocess.STDOUT, start_new_session=True,
                                   cwd=str(MODULE_DIRECTORY), env=environment)
    finally:
        os.close(handle)
    return {"started": True, "unit": DETACHED_UNIT, "dataRoot": str(data_root), "pid": process.pid,
            "log": log, "argv": argv, "detail": detail}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="storage_cutover", description=__doc__.splitlines()[0])
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--mycelium-source", required=True, dest="source")
    parser.add_argument("--target", required=True)
    parser.add_argument("--scope", action="append", dest="scopes")
    parser.add_argument("--migrate", action="store_true")
    parser.add_argument("--service")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--detach", action="store_true")
    options = parser.parse_args(argv)
    if options.scopes and not options.migrate:
        parser.error("--scope requires --migrate")
    arguments = sys.argv[1:] if argv is None else list(argv)
    if options.detach:
        report = detach([sys.executable, "-B", "-m", "storage_cutover", *arguments],
                        data_root=options.data_root)
    else:
        report = run(options.data_root, options.source, options.target, scopes=options.scopes,
                     migrate=options.migrate, service=options.service, timeout=options.timeout)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("state") == "done" or report.get("started") else 1


if __name__ == "__main__":
    sys.exit(main())

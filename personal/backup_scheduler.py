"""One explicit scheduler per leased installation. Production hosts leave it off."""
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import threading

from memories import checked_database

RETRY_SECONDS = 900
CURSOR_STATES = ("idle", "running", "interrupted", "complete", "error")


def _now():
    return datetime.now(timezone.utc)


def _empty_status():
    return dict(state="idle", detail="", lastRun=None, lastError=None,
                nextDue=None, lastAttempt=None, retryAt=None, interval=None)


class BackupScheduler:
    def __init__(self, library, root, *, autostart=False, run=None, policy=None,
                 cursor_name="backup_scheduler.json"):
        """A leased scheduler loop. `run` replaces the archived sweep and
        `policy` its interval source; the defaults keep backup behaviour."""
        self._library = library
        self._owner = library._owner
        self._run = run if run is not None else (lambda: library.backup_all(kind="scheduled"))
        self._policy_fn = policy if policy is not None else library.backup_policy
        if Path(root) != library.root or not self._owner.scheduler.acquire(blocking=False):
            raise ValueError("A scheduler requires exclusive ownership of this installation.")
        try:
            self._lock = threading.Lock()
            self._wake = threading.Event()
            self._owner.schedule_wake = self._wake
            self._closed = self._pending = self._running = False
            self._worker = None
            self._path = checked_database(library.root / cursor_name)
            self._status = self._load_cursor()
            self._due(_now())
            self._save()
            if autostart:
                self._worker = threading.Thread(target=self._loop, name="backup-scheduler", daemon=True)
                self._worker.start()
        except BaseException:
            self._owner.scheduler.release()
            raise

    def _load_cursor(self):
        """Restore the persisted cursor, quarantining an unreadable one.

        A corrupt or unreadable cursor never leaves the scheduler unconstructible:
        the evidence is renamed beside the live file and a safe default cursor is
        rebuilt. The rebuild triggers nothing destructive and, because it carries
        no `lastRun`, `_due` seeds `nextDue` one policy interval from now — so a
        rebuilt cursor never fires a sweep by itself; only the policy genuinely
        elapsing (or an explicit `request_run`) does."""
        if not self._path.exists():
            return _empty_status()
        try:
            saved = json.loads(self._path.read_text("utf8"))
            status = self._check_cursor(saved)
        except (OSError, ValueError) as error:
            self._quarantine(error)
            return _empty_status()
        if status["state"] == "running":
            status.update(state="interrupted", detail="Interrupted before completion")
        return status

    @staticmethod
    def _check_cursor(saved):
        """Validate a persisted cursor; anything unexpected is treated as corrupt."""
        if not isinstance(saved, dict):
            raise ValueError("Backup schedule cursor is not a JSON object.")
        status = _empty_status()
        status.update({key: saved[key] for key in status if key in saved})
        if status["state"] not in CURSOR_STATES:
            raise ValueError("Backup schedule cursor has an unknown state.")
        for key in ("detail", "lastError"):
            if status[key] is not None and not isinstance(status[key], str):
                raise ValueError(f"Backup schedule cursor has an invalid {key}.")
        for key in ("lastRun", "nextDue", "lastAttempt", "retryAt"):
            value = status[key]
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError(f"Backup schedule cursor has an invalid {key}.")
                BackupScheduler._parse(value)
        interval = status["interval"]
        if interval is not None and (isinstance(interval, bool) or not isinstance(interval, int)):
            raise ValueError("Backup schedule cursor has an invalid interval.")
        return status

    def _quarantine(self, error):
        """Keep the unreadable cursor as evidence beside the live file; never delete it."""
        stamp = _now().strftime("%Y%m%dT%H%M%S%f")
        target = self._path.with_name(f"{self._path.name}.corrupt-{stamp}")
        suffix = 0
        while target.exists():
            suffix += 1
            target = self._path.with_name(f"{self._path.name}.corrupt-{stamp}-{suffix}")
        try:
            os.replace(self._path, target)
        except OSError:
            logging.exception("Could not quarantine the unreadable backup schedule cursor %s", self._path)
            return
        logging.warning("Quarantined the unreadable backup schedule cursor %s as %s (%s)",
                        self._path, target, error)

    def _save(self):
        self._owner.check()
        checked_database(self._path)
        with tempfile.NamedTemporaryFile("w", dir=self._path.parent, delete=False) as out:
            json.dump(self._status, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, self._path)
        self._library._fsync_directory(self._path.parent)

    def status(self):
        with self._lock:
            return dict(self._status)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._wake.set()
        if self._worker is not None:
            self._worker.join()
        with self._lock:
            if not self._running:
                self._release()

    def _release(self):
        if self._owner.schedule_wake is self._wake:
            self._owner.schedule_wake = None
            self._owner.scheduler.release()

    def request_run(self):
        with self._lock:
            if self._closed or self._running or self._pending:
                return False
            self._pending = True
            self._wake.set()
            return True

    @staticmethod
    def _parse(value):
        if value:
            result = datetime.fromisoformat(value)
            if result.tzinfo is None:
                raise ValueError("Invalid backup schedule timestamp.")
            return result

    def _due(self, now):
        hours = self._policy_fn()["intervalHours"]
        status = self._status
        if hours != status["interval"] or (hours and not status["nextDue"]):
            origin = self._parse(status["lastRun"]) or now
            due = origin + timedelta(hours=hours) if hours else None
            status.update(nextDue=due.isoformat() if due else None, interval=hours, retryAt=None)
            self._save()
        target = self._next()
        return bool(target and now >= target)

    def _next(self):
        """The earliest pending deadline.

        A failed sweep's `retryAt` is a bound on overdue work: it must never be
        masked by a later interval `nextDue`, and it applies even when the
        policy interval is disabled (`intervalHours=0`), so an explicit run that
        failed is still retried within `RETRY_SECONDS` rather than never.
        Nothing is pending when both are absent, so a disabled policy with no
        failed attempt never wakes on its own."""
        pending = [value for value in (self._parse(self._status["nextDue"]),
                                       self._parse(self._status["retryAt"])) if value]
        return min(pending) if pending else None

    def _loop(self):
        while True:
            self._wake.clear()
            try:
                with self._lock:
                    if self._closed:
                        return
                    now = _now()
                    due = self._pending or self._due(now)
                    target = self._next()
                if due:
                    self.run_once()
                    continue
                delay = max(1, (target - now).total_seconds()) if target else None
            except Exception:
                logging.exception("Backup scheduling failed")
                delay = RETRY_SECONDS
            self._wake.wait(delay)

    def run_once(self):
        with self._lock:
            if self._closed or self._running:
                return False
            self._pending = False
            self._due(_now())
            self._status.update(state="running", lastAttempt=_now().isoformat(), lastError=None)
            self._save()
            self._running = True
        try:
            results = self._run()
            failed = [r.get("error") or "No verified snapshot" for r in results
                      if r.get("error") or not r.get("verified")]
            if results:
                detail = f"{len(results) - len(failed)} of {len(results)} minds archived."
            else:
                # An empty sweep is a success: nothing was registered to archive,
                # so nothing failed. It advances the success cursor and clears any
                # retry instead of recording an error and retrying every 15 min.
                detail = "No registered minds to archive."
            error = "; ".join(failed) or None
        except Exception as exc:
            error = detail = str(exc) or type(exc).__name__
        with self._lock:
            try:
                now = _now()
                if error:
                    retry = now + timedelta(seconds=RETRY_SECONDS)
                    self._status.update(state="error", lastError=error, detail=detail, retryAt=retry.isoformat())
                else:
                    hours = self._status["interval"]
                    due = now + timedelta(hours=hours)
                    self._status.update(state="complete", detail=detail, lastRun=now.isoformat(),
                                        nextDue=due.isoformat() if hours else None, retryAt=None)
                self._save()
                return not error
            finally:
                self._running = False
                if self._closed:
                    self._release()

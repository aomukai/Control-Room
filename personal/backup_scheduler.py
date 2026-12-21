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


def _now():
    return datetime.now(timezone.utc)


class BackupScheduler:
    def __init__(self, library, root, *, autostart=False):
        self._library = library
        self._owner = library._owner
        if Path(root) != library.root or not self._owner.scheduler.acquire(blocking=False):
            raise ValueError("A scheduler requires exclusive ownership of this installation.")
        try:
            self._lock = threading.Lock()
            self._wake = threading.Event()
            self._owner.schedule_wake = self._wake
            self._closed = self._pending = self._running = False
            self._worker = None
            self._path = checked_database(library.root / "backup_scheduler.json")
            self._status = dict(state="idle", detail="", lastRun=None, lastError=None,
                                nextDue=None, lastAttempt=None, retryAt=None, interval=None)
            if self._path.exists():
                saved = json.loads(self._path.read_text("utf8"))
                self._status.update({k: saved[k] for k in self._status if k in saved})
                if self._status["state"] == "running":
                    self._status.update(state="interrupted", detail="Interrupted before completion")
            self._due(_now())
            self._save()
            if autostart:
                self._worker = threading.Thread(target=self._loop, name="backup-scheduler", daemon=True)
                self._worker.start()
        except BaseException:
            self._owner.scheduler.release()
            raise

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
        hours = self._library.backup_policy()["intervalHours"]
        status = self._status
        if hours != status["interval"] or (hours and not status["nextDue"]):
            origin = self._parse(status["lastRun"]) or now
            due = origin + timedelta(hours=hours) if hours else None
            status.update(nextDue=due.isoformat() if due else None, interval=hours, retryAt=None)
            self._save()
        return bool(hours and now >= self._next())

    def _next(self):
        due = self._parse(self._status["nextDue"])
        retry = self._parse(self._status["retryAt"])
        return max(due, retry) if due and retry else due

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
            results = self._library.backup_all(kind="scheduled")
            failed = [r.get("error") or "No verified snapshot" for r in results
                      if r.get("error") or not r.get("verified")]
            detail = f"{len(results) - len(failed)} of {len(results)} minds archived."
            error = "; ".join(failed) or (None if results else "No registered minds.")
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

"""Single-owner backup scheduling for the Mycelium stores.

One durable next-due cursor lives beside the data root, like
``dream_scheduler.json``. The policy itself (destination, interval, retention)
is the catalog's ``storage_settings`` row; this file only records when the next
sweep is owed. A missed run is caught up on the next check and never overlaps a
sweep in flight. Nothing here wakes a model.
"""

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time


CHECK_SECONDS = 30
STATUS_KEYS = ("state", "detail", "lastRun", "nextDue", "lastError")


def _now():
    return datetime.now(timezone.utc)


class BackupScheduler:
    def __init__(self, library, root, *, autostart=True):
        self._library = library
        self._path = Path(root) / "backup_scheduler.json"
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = self._pending = self._running = False
        self._interval = None
        self._status = dict.fromkeys(STATUS_KEYS)
        self._status["state"] = "idle"
        try:
            saved = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, dict):
            for key in STATUS_KEYS:
                if key in saved:
                    self._status[key] = saved[key]
            if self._status["state"] == "running":
                self._status.update(state="interrupted", detail="Interrupted before completion")
        with self._lock:
            self._tick(_now())
        self._worker = None
        if autostart:
            self._worker = threading.Thread(target=self._loop, name="backup-scheduler", daemon=True)
            self._worker.start()

    def _save(self):
        with tempfile.NamedTemporaryFile("w", dir=self._path.parent, delete=False) as out:
            try:
                json.dump(self._status, out)
                out.close()
                os.replace(out.name, self._path)
            finally:
                Path(out.name).unlink(missing_ok=True)

    def status(self):
        with self._lock:
            return dict(self._status)

    def close(self):
        with self._lock:
            self._closed = True
            self._wake.set()
        if self._worker is not None and threading.current_thread() is not self._worker:
            self._worker.join(timeout=1)

    def request_run(self):
        with self._lock:
            if self._closed or self._running:
                return False
            self._pending = True
            self._wake.set()
            return True

    def run_once(self):
        """Run one sweep now, synchronously, for an explicit operator request."""
        self._run_once(automatic=False)

    def _due(self, now):
        """Recompute the cursor for the current interval and report due-ness."""
        hours = self._library.backup_policy()["intervalHours"]
        if hours != self._interval:
            self._interval = hours
            last = self._parse(self._status.get("lastRun")) or now
            self._status["nextDue"] = (last + timedelta(hours=hours)).isoformat() if hours else None
        if not hours:
            return False
        due = self._parse(self._status.get("nextDue"))
        if due is None:
            self._status["nextDue"] = (now + timedelta(hours=hours)).isoformat()
            return False
        return now >= due

    def _tick(self, now):
        """Seed or refresh the cursor without running anything (constructor use)."""
        hours = self._library.backup_policy()["intervalHours"]
        self._interval = hours
        if not hours:
            self._status["nextDue"] = None
        elif self._parse(self._status.get("nextDue")) is None:
            last = self._parse(self._status.get("lastRun")) or now
            self._status["nextDue"] = (last + timedelta(hours=hours)).isoformat()

    @staticmethod
    def _parse(value):
        if not isinstance(value, str):
            return None
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None

    def _loop(self):
        while True:
            self._wake.clear()
            with self._lock:
                if self._closed:
                    return
                due = self._pending or self._due(_now())
            if due:
                try:
                    self._run_once(automatic=True)
                except Exception:
                    logging.exception("Backup scheduler sweep failed")
            self._wake.wait(CHECK_SECONDS)

    def _run_once(self, *, automatic):
        with self._lock:
            if self._closed or self._running:
                return
            self._running = True
            self._pending = False
            self._status.update(state="running", detail="", lastError=None)
            try:
                self._save()
            except OSError:
                self._running = False
                raise
        try:
            results = self._library.backup_all(kind="scheduled")
            failures = [item["error"] for item in results if item.get("error")]
            archived = len(results) - len(failures)
            state = "error" if failures and not archived else "complete"
            detail = f"{archived} of {len(results)} minds archived."
            error = "; ".join(failures) or None
        except Exception as exc:
            state, detail, error = "error", str(exc), str(exc)
        with self._lock:
            now = _now()
            self._running = False
            self._status.update(state=state, detail=detail, lastError=error, lastRun=now.isoformat())
            hours = self._library.backup_policy()["intervalHours"]
            self._status["nextDue"] = (now + timedelta(hours=hours)).isoformat() if hours else None
            self._save()

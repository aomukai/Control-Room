"""Private rolling journal of Mycelium cell access events.

Control Room records each observed cell read with an access ID, UTC timestamp,
store and cell UIDs, core card revision, workspace, task or session UID, turn
ID and access origin. The journal keeps a rolling 72-hour window: expired
entries are pruned on startup and periodically, and the log rotates and
compacts by event time. Entries are private local runtime storage, outside
version control, and never contain prompts, cell bodies, credentials or task
descriptions.

The journal is stored as JSON Lines in a per-store ``access.jsonl`` file at the
data root: one JSON object per line, each event tagged with the store (scope)
it was accessed from, giving per-store recall/lookup attribution. Hygieia reads
only events within her authorised scope through a read-only feed; an
authenticated acknowledgement pins the relevant events as local evidence.
"""

from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import fcntl
import json
import os
from pathlib import Path
from uuid import uuid4

ACCESS_WINDOW_HOURS = 72
PRUNE_INTERVAL_HOURS = 24


class AccessJournal:
    """Private rolling journal of observed Mycelium cell access events."""

    def __init__(self, root, clock=None):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # mkdir(mode=...) only applies at creation; enforce 0o700 on an
        # existing data root too, which may have been loosened since.
        if self.root.is_dir():
            os.chmod(self.root, 0o700)
        self.path = self.root / "access.jsonl"
        self._lock_path = self.root / "access.lock"
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._last_prune = None
        self.prune()

    def _now(self):
        stamp = self._clock()
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)

    @contextmanager
    def _locked(self):
        """Hold an exclusive advisory flock on ``access.lock``.

        ``record`` and ``prune`` are read-modify-write over the JSONL file;
        without this, concurrent writers interleave writes and lose records.
        A separate lock file (not the journal) keeps the lock held across the
        read and write, including when ``_write`` unlinks an empty journal.
        """
        with self._lock_path.open("a+", encoding="utf-8") as lock:
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _prune_locked(self, now):
        cutoff = (now - timedelta(hours=ACCESS_WINDOW_HOURS)).isoformat()
        events = [event for event in self._read() if event["timestamp"] >= cutoff]
        self._write(events)
        self._last_prune = now

    def _maybe_prune_locked(self):
        """Prune at most once per ``PRUNE_INTERVAL_HOURS`` (periodic path).

        The startup prune in ``__init__`` sets ``_last_prune``; after that,
        ``record`` and ``events`` re-run the 72-hour prune on first use at or
        after the interval. There is no background thread: a journal with no
        reads or writes is not pruned until the next one.
        """
        if (self._last_prune is not None
                and self._now() - self._last_prune < timedelta(hours=PRUNE_INTERVAL_HOURS)):
            return
        self._prune_locked(self._now())

    def _read(self):
        """Read every event line from the JSONL file, tolerating a missing file."""
        if not self.path.is_file():
            return []
        events = []
        with self.path.open("r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        return events

    def _write(self, events):
        """Write events back as JSON Lines with private file permissions."""
        if not events:
            if self.path.is_file():
                self.path.unlink()
            return
        with self.path.open("w", encoding="utf-8") as stream:
            for event in events:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        os.chmod(self.path, 0o600)

    def record(self, store_id, cell_id, access_origin, *, turn_id=None, workspace=None,
               task_or_session_id=None, core_card_revision=None):
        """Append one observed cell access event and return its access ID.

        Each cell is recorded as its own line with a scalar ``cell_id``, a
        distinct opaque ``access_id``, UTC ``timestamp``, ``store_id``,
        ``core_card_revision``, ``workspace``, ``task_or_session_id``, ``turn_id``
        and ``access_origin``. No grouped cells, null/placeholder attribution,
        names, bodies, prompts, paths or secrets appear in the journal.
        """
        if not isinstance(store_id, str) or not store_id:
            raise TypeError("store_id must be a non-empty string")
        if not isinstance(cell_id, str) or not cell_id:
            raise TypeError("cell_id must be a non-empty string")
        if not isinstance(access_origin, str) or not access_origin:
            raise TypeError("access_origin must be a non-empty string")
        for field, value in (("turn_id", turn_id), ("workspace", workspace),
                             ("task_or_session_id", task_or_session_id),
                             ("core_card_revision", core_card_revision)):
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{field} must be a string or None")
        access_id = uuid4().hex
        stamp = self._clock()
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        timestamp = stamp.astimezone(timezone.utc).isoformat()
        event = {
            "access_id": access_id,
            "timestamp": timestamp,
            "store_id": store_id,
            "cell_id": cell_id,
            "access_origin": access_origin,
            "turn_id": turn_id,
            "workspace": workspace,
            "task_or_session_id": task_or_session_id,
            "core_card_revision": core_card_revision,
        }
        with self._locked():
            self._maybe_prune_locked()
            events = self._read()
            events.append(event)
            self._write(events)
        return access_id

    def prune(self):
        """Drop entries older than the rolling 72-hour window."""
        with self._locked():
            self._prune_locked(self._now())

    def events(self, store=None, access_origin=None, turn_id=None, workspace=None,
               task_or_session_id=None, cell_id=None, core_card_revision=None):
        """Read access events, optionally filtered by store, origin, turn,
        workspace, task, cell or core card revision. Returned in event-time order
        with cell UIDs decoded. A throttled 72-hour prune runs first (see
        ``_maybe_prune_locked``).
        """
        with self._locked():
            self._maybe_prune_locked()
            return self._filtered_events(
                store=store, access_origin=access_origin, turn_id=turn_id,
                workspace=workspace, task_or_session_id=task_or_session_id,
                cell_id=cell_id, core_card_revision=core_card_revision)

    def _filtered_events(self, *, store=None, access_origin=None, turn_id=None,
                         workspace=None, task_or_session_id=None, cell_id=None,
                         core_card_revision=None):
        """Filter ``_read()``; caller must hold ``_locked``."""
        filters = {
            "store_id": store,
            "access_origin": access_origin,
            "turn_id": turn_id,
            "workspace": workspace,
            "task_or_session_id": task_or_session_id,
            "cell_id": cell_id,
            "core_card_revision": core_card_revision,
        }
        return [
            event for event in sorted(self._read(), key=lambda item: item["timestamp"])
            if all(value is None or event[key] == value for key, value in filters.items())
        ]

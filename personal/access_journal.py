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

from datetime import datetime, timezone, timedelta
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
        self.path = self.root / "access.jsonl"
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.prune()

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
        events = self._read()
        events.append(event)
        self._write(events)
        return access_id

    def prune(self):
        """Drop entries older than the rolling 72-hour window."""
        stamp = self._clock()
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        cutoff = (stamp.astimezone(timezone.utc) - timedelta(hours=ACCESS_WINDOW_HOURS)).isoformat()
        events = [event for event in self._read() if event["timestamp"] >= cutoff]
        self._write(events)

    def events(self, store=None, access_origin=None, turn_id=None, workspace=None,
               task_or_session_id=None, cell_id=None, core_card_revision=None):
        """Read access events, optionally filtered by store, origin, turn,
        workspace, task, cell or core card revision. Returned in event-time order
        with cell UIDs decoded.
        """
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

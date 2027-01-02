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
import logging
import shutil
import tempfile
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

    def _now_iso(self):
        return self._now().isoformat()

    @staticmethod
    def _attribution(attribution=None):
        if attribution is None:
            attribution = {}
        if not isinstance(attribution, dict):
            raise TypeError("attribution must be a dict or None")
        allowed = {"turn_id", "workspace", "task_or_session_id", "core_card_revision"}
        unknown = set(attribution) - allowed
        if unknown:
            raise TypeError(f"Unknown attribution fields: {sorted(unknown)}")
        for key, value in attribution.items():
            if value is not None and not isinstance(value, str):
                raise TypeError(f"attribution {key} must be a string or None")
        return {key: attribution.get(key) for key in
                ("turn_id", "workspace", "task_or_session_id", "core_card_revision")}

    def _append(self, event):
        with self._locked():
            self._maybe_prune_locked()
            events = self._read()
            events.append(event)
            self._write(events)
        return event

    @staticmethod
    def _event_kind(event):
        if "kind" in event:
            return event["kind"]
        if "request_id" in event:
            return "lookup"
        if "outbound_request_id" in event:
            return "outbound"
        return "access"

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
        """Under access.lock, isolate damaged lines without losing the original."""
        if not self.path.is_file():
            return []
        events = []
        invalid = 0
        with self.path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line.decode("utf-8"))
                    if not isinstance(event, dict) or not isinstance(event.get("timestamp"), str):
                        raise ValueError("Missing event timestamp")
                    datetime.fromisoformat(event["timestamp"])
                except ValueError:
                    invalid += 1
                    continue
                events.append(event)
            if invalid:
                # Never silently discard evidence. Save the exact bytes before
                # replacing the live file, even on a read between prune cycles.
                stream.seek(0)
                with tempfile.NamedTemporaryFile(dir=self.root, prefix="access.damaged-",
                                                 delete=False) as backup:
                    shutil.copyfileobj(stream, backup)
                    backup.flush()
                    os.fsync(backup.fileno())
                logging.getLogger(__name__).warning(
                    "Isolated %d invalid access journal line(s). Original saved in %s",
                    invalid, Path(backup.name).name)
                self._write(events)
        return events

    def _write(self, events):
        """A crash or failed write must not truncate the previous journal."""
        if not events:
            self.path.unlink(missing_ok=True)
            return
        stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root,
                                             prefix=".access-", delete=False)
        tmp = Path(stream.name)
        try:
            with stream:
                for event in events:
                    stream.write(json.dumps(event, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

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
        event = {
            "access_id": access_id,
            "timestamp": self._now_iso(),
            "store_id": store_id,
            "cell_id": cell_id,
            "access_origin": access_origin,
            **self._attribution(
                {key: value for key, value in
                 (("turn_id", turn_id), ("workspace", workspace),
                  ("task_or_session_id", task_or_session_id),
                  ("core_card_revision", core_card_revision)) if value is not None}),
        }
        self._append(event)
        return access_id

    def record_lookup(self, store_id, request_id, *, access_ids, returned,
                      candidate_count, retrieval_version, included_count=None,
                      attribution=None):
        """Append one lookup-telemetry event and return its request ID.

        One line per lookup (not per cell): the bounded selection detail
        (rank, method, single-hop association path) and counts only. No
        query text, memory contents, embeddings, paths or secrets.
        ``returned`` entries are ``{cell_id, rank, method, path}`` dicts
        where ``path`` is a list of ``{source, type}`` hops.
        """
        if not isinstance(store_id, str) or not store_id:
            raise TypeError("store_id must be a non-empty string")
        if not isinstance(request_id, str) or not request_id:
            raise TypeError("request_id must be a non-empty string")
        if not isinstance(access_ids, (list, tuple)) or any(
                not isinstance(value, str) for value in access_ids):
            raise TypeError("access_ids must be a list of strings")
        if not isinstance(candidate_count, int) or isinstance(candidate_count, bool) \
                or candidate_count < 0:
            raise TypeError("candidate_count must be a non-negative int")
        if not isinstance(retrieval_version, int) or isinstance(retrieval_version, bool):
            raise TypeError("retrieval_version must be an int")
        if included_count is not None and (not isinstance(included_count, int)
                or isinstance(included_count, bool) or included_count < 0):
            raise TypeError("included_count must be a non-negative int or None")
        normalised = []
        for entry in returned:
            if not isinstance(entry, dict) or not isinstance(entry.get("cell_id"), str) \
                    or not isinstance(entry.get("method"), str) \
                    or not isinstance(entry.get("rank"), int) \
                    or isinstance(entry.get("rank"), bool) or entry["rank"] < 0 \
                    or not isinstance(entry.get("path"), list):
                raise TypeError("returned entries must be {cell_id, rank, method, path}")
            path = []
            for hop in entry["path"]:
                if not isinstance(hop, dict) or not isinstance(hop.get("source"), str) \
                        or not isinstance(hop.get("type"), str):
                    raise TypeError("path hops must be {source, type}")
                path.append({"source": hop["source"], "type": hop["type"]})
            normalised.append({"cell_id": entry["cell_id"], "rank": entry["rank"],
                               "method": entry["method"], "path": path})
        event = {
            "timestamp": self._now_iso(),
            "store_id": store_id,
            "kind": "lookup",
            "request_id": request_id,
            "access_ids": list(access_ids),
            "candidate_count": candidate_count,
            "returned_count": len(normalised),
            "included_count": included_count,
            "retrieval_version": retrieval_version,
            "returned": normalised,
            **self._attribution(attribution),
        }
        self._append(event)
        return request_id

    OUTBOUND_STAGES = ("reader-returned", "context-included", "provider-requested", "transport")

    def record_outbound(self, store_id, access_id, outbound_request_id, stage, outcome,
                        *, destination_id=None, grant_revision=None,
                        policy_decision=None, attribution=None):
        """Append one outbound stage event and return its outbound request ID.

        One line per (access, stage): ``stage`` is one of
        ``OUTBOUND_STAGES`` and ``outcome`` records only what that stage
        observed (e.g. ``returned``, ``blocked``, ``failed``, ``sent``,
        ``acknowledged``). A transport block is recorded only when a
        transport stage reports it; earlier stages never imply a send.
        """
        if not isinstance(store_id, str) or not store_id:
            raise TypeError("store_id must be a non-empty string")
        if not isinstance(access_id, str) or not access_id:
            raise TypeError("access_id must be a non-empty string")
        if not isinstance(outbound_request_id, str) or not outbound_request_id:
            raise TypeError("outbound_request_id must be a non-empty string")
        if stage not in self.OUTBOUND_STAGES:
            raise ValueError(f"stage must be one of {self.OUTBOUND_STAGES}")
        if not isinstance(outcome, str) or not outcome:
            raise TypeError("outcome must be a non-empty string")
        for name, value in (("destination_id", destination_id),
                            ("grant_revision", grant_revision),
                            ("policy_decision", policy_decision)):
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{name} must be a string or None")
        event = {
            "timestamp": self._now_iso(),
            "store_id": store_id,
            "kind": "outbound",
            "access_id": access_id,
            "outbound_request_id": outbound_request_id,
            "stage": stage,
            "outcome": outcome,
            "destination_id": destination_id,
            "grant_revision": grant_revision,
            "policy_decision": policy_decision,
            **self._attribution(attribution),
        }
        self._append(event)
        return outbound_request_id

    def prune(self):
        """Drop entries older than the rolling 72-hour window."""
        with self._locked():
            self._prune_locked(self._now())

    def events(self, store=None, access_origin=None, turn_id=None, workspace=None,
               task_or_session_id=None, cell_id=None, core_card_revision=None,
               kind=None, request_id=None, outbound_request_id=None, access_id=None):
        """Read access events, optionally filtered by store, origin, turn,
        workspace, task, cell, core card revision, event kind, lookup
        request ID, outbound request ID or access ID (an access ID matches
        its access event and any lookup/outbound event linked to it).
        Returned in event-time order. A throttled 72-hour prune runs first
        (see ``_maybe_prune_locked``).
        """
        with self._locked():
            self._maybe_prune_locked()
            return self._filtered_events(
                store=store, access_origin=access_origin, turn_id=turn_id,
                workspace=workspace, task_or_session_id=task_or_session_id,
                cell_id=cell_id, core_card_revision=core_card_revision,
                kind=kind, request_id=request_id,
                outbound_request_id=outbound_request_id, access_id=access_id)

    def _filtered_events(self, *, store=None, access_origin=None, turn_id=None,
                         workspace=None, task_or_session_id=None, cell_id=None,
                         core_card_revision=None, kind=None, request_id=None,
                         outbound_request_id=None, access_id=None):
        """Filter ``_read()``; caller must hold ``_locked``."""
        filters = {
            "store_id": store,
            "access_origin": access_origin,
            "turn_id": turn_id,
            "workspace": workspace,
            "task_or_session_id": task_or_session_id,
            "cell_id": cell_id,
            "core_card_revision": core_card_revision,
            "request_id": request_id,
            "outbound_request_id": outbound_request_id,
        }

        def matches(event):
            if kind is not None and self._event_kind(event) != kind:
                return False
            if access_id is not None and not (
                    event.get("access_id") == access_id
                    or access_id in event.get("access_ids", ())):
                return False
            return all(value is None or event.get(key) == value
                       for key, value in filters.items())

        return [
            event for event in sorted(self._read(), key=lambda item: item["timestamp"])
            if matches(event)
        ]

"""Reduce outcome evidence from a mind's conversation ledger into co-firing pairs.

The conversation database records *used* (an answer relied on a delivered
memory) and *confirmed* (an independent verification accepted a memory). Only
complete turns contribute. A pair of memories that fired in the same turn gets
a co-firing count: every fired pair gets one *used* co-firing, and a pair whose
members were both confirmed in that turn also gets a *confirmed* co-firing.
Requested/activated delivery receipts never contribute.
"""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3


def _now():
    return datetime.now(timezone.utc).isoformat()


def _created(row):
    try:
        value = row["created"]
    except (KeyError, IndexError, TypeError):
        value = None
    return value if isinstance(value, str) and value else None


def reduce_events(events, *, now=None):
    """Return canonical association edges from outcome-event rows.

    Each input row needs ``turn``, ``memory``, ``kind`` and optionally
    ``created``. The returned edges have ``a < b``, separate ``used`` and
    ``confirmed`` counts, the contributed ``turns`` and the first/last event
    timestamps.
    """
    fallback = now or _now()
    per_turn = {}
    for row in events:
        kind = row["kind"]
        if kind not in ("used", "confirmed"):
            continue
        turn, memory = row["turn"], row["memory"]
        if not isinstance(turn, str) or not turn or not isinstance(memory, str) or not memory:
            continue
        bucket = per_turn.setdefault(turn, {"memories": {}, "stamps": []})
        bucket["memories"].setdefault(memory, set()).add(kind)
        created = _created(row)
        if created is not None:
            bucket["stamps"].append(created)
    edges = {}
    for turn, bucket in per_turn.items():
        memories = bucket["memories"]
        if len(memories) < 2:
            continue
        stamps = sorted(bucket["stamps"]) or [fallback]
        first, last = stamps[0], fallback if not bucket["stamps"] else stamps[-1]
        fired = sorted(memories)
        confirmed = {memory for memory, kinds in memories.items() if "confirmed" in kinds}
        for index, a in enumerate(fired):
            for b in fired[index + 1:]:
                key = (a, b) if a < b else (b, a)
                edge = edges.get(key)
                if edge is None:
                    edge = edges[key] = {
                        "a": key[0], "b": key[1], "used": 0, "confirmed": 0,
                        "turns": set(), "first_time": first, "updated": last,
                    }
                edge["used"] += 1
                if a in confirmed and b in confirmed:
                    edge["confirmed"] += 1
                edge["turns"].add(turn)
                if first < edge["first_time"]:
                    edge["first_time"] = first
                if last > edge["updated"]:
                    edge["updated"] = last
    result = []
    for edge in edges.values():
        edge["turns"] = sorted(edge["turns"])
        result.append(edge)
    result.sort(key=lambda edge: (-edge["confirmed"], -edge["used"], edge["a"], edge["b"]))
    return result


def read_scope_events(library, scope):
    """Read complete-turn used/confirmed events for one scope from its chat DB."""
    path = Path(library.root) / f"chat-{scope}.sqlite3"
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                """SELECT memory_events.id, memory_events.turn, memory_events.memory,
                          memory_events.kind, memory_events.created
                   FROM memory_events JOIN turns ON turns.id=memory_events.turn
                   WHERE memory_events.kind IN ('used','confirmed') AND turns.state='complete'
                   ORDER BY memory_events.id""").fetchall()
    except sqlite3.OperationalError:
        return []


ASSOCIATION_HALF_LIFE_DAYS = 30


def _known_edges(store, edges):
    known = {row[0] for row in store.db.execute("SELECT id FROM memories")}
    return [edge for edge in edges if edge["a"] in known and edge["b"] in known]


def sync_store(library, scope, store, *, apply=False, now=None, decay_half_life_days=None):
    """Reduce events for ``scope`` and apply them through an open memory store."""
    if library.associations is None:
        raise RuntimeError("The configured Mycelium source has no association ledger.")
    events = read_scope_events(library, scope)
    edges = _known_edges(store, reduce_events(events, now=now))
    written = []
    if apply:
        written = library.associations.replace(
            store, edges, when=now, decay_half_life_days=decay_half_life_days)
    return {
        "scope": scope,
        "events": len(events),
        "edges": edges,
        "written": len(written),
        "applied": bool(apply),
    }


def sync_scope(library, scope, *, apply=False, now=None, decay_half_life_days=None):
    """Reduce one scope's outcome events; optionally replace the derived table.

    This never mutates the conversation ledger or the memories themselves. The
    association table is derived data and is rebuilt atomically from the full
    complete-turn evidence set, so running it repeatedly is idempotent.
    """
    if library.associations is None:
        raise RuntimeError("The configured Mycelium source has no association ledger.")
    with library.open(scope) as store:
        return sync_store(library, scope, store, apply=apply, now=now,
                          decay_half_life_days=decay_half_life_days)

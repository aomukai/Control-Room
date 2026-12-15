"""Consolidate fragmented Mycelium cells into one sealed cell per logical memory.

Reads the legacy `position-ridge-v1` cells, reconstructs and verifies the exact
memory text, re-encodes it with the compact `position-ridge-bits-v1` reader,
and (only with --apply) transactionally replaces the cluster's old cells with
one cell keeping the logical id, metadata and provenance. Dry-run by default.

Usage:
  python consolidate_cells.py <store.sqlite3> [--source DIR] [--apply] [--limit N]
  python consolidate_cells.py <store.sqlite3> --vacuum   # reclaim disk after --apply
"""
from contextlib import closing
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time


def load_memory(source):
    source = Path(source).expanduser().resolve()
    if not (source / "mycelium" / "memory.py").is_file():
        raise SystemExit("Missing mycelium source directory")
    sys.path.insert(0, str(source))
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        from mycelium import memory
    finally:
        sys.dont_write_bytecode = previous
        sys.path.pop(0)
    if source not in Path(memory.__file__).resolve().parents:
        raise SystemExit("memory module did not load from the given source")
    return memory


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _decode(memory, row):
    """Verify one sealed cell and return its decoded text (or raise)."""
    reader = row["reader"]
    if reader not in (memory.READER, memory.BIT_READER):
        raise ValueError("unsupported reader")
    blob = row["weights"]
    if _sha(blob) != row["weight_hash"]:
        raise ValueError("weight integrity failure")
    raw = memory.recall(blob, row["length"], reader)
    if _sha(raw) != row["payload_hash"]:
        raise ValueError("payload mismatch")
    return raw.decode("utf-8")


def _plan_cluster(memory, db, cluster, sample_limit=None):
    """Return (text, old_rows, new_blob, stats) or an issue string tuple."""
    rows = db.execute(
        "SELECT id,reader,weights,weight_hash,payload_hash,length,cluster,event_time,"
        "added_time,source FROM memories WHERE cluster=? ORDER BY id", (cluster,)).fetchall()
    if not rows:
        return None, "missing_cluster"
    if rows[0]["id"] != cluster:
        return None, "first_id_not_cluster"
    if len(rows) == 1 and rows[0]["reader"] == memory.BIT_READER:
        return None, "already_consolidated"
    if any(row["reader"] != memory.READER for row in rows):
        return None, "mixed_or_unknown_reader"
    for field in ("source", "event_time", "added_time"):
        if any(row[field] != rows[0][field] for row in rows):
            return None, "metadata_mismatch"
    ids = [row["id"] for row in rows]
    expected = [cluster] + [f"{cluster}-{n:04d}" for n in range(1, len(rows))]
    if ids != expected:
        return None, "non_contiguous_ids"
    placeholders = ",".join("?" for _ in ids)
    outside = db.execute(
        f"SELECT 1 FROM links WHERE (src IN ({placeholders}) OR dst IN ({placeholders})) "
        f"AND NOT (src IN ({placeholders}) AND dst IN ({placeholders})) LIMIT 1",
        (*ids, *ids, *ids, *ids)).fetchone()
    if outside:
        return None, "external_link"
    try:
        texts = [_decode(memory, row) for row in rows]
    except (ValueError, KeyError, UnicodeDecodeError, RuntimeError) as error:
        return None, "unreadable:" + str(error)[:120]
    text = "".join(texts)
    try:
        blob, length, payload_hash = memory.learn_cell(text)
    except ValueError as error:
        return None, "learn_failed:" + str(error)[:120]
    if memory.recall(blob, length, memory.BIT_READER) != text.encode("utf-8"):
        return None, "verify_failed"
    return (text, rows, blob, length, payload_hash), None


def _apply_cluster(db, cluster, rows, blob, length, payload_hash, memory):
    ids = [row["id"] for row in rows]
    old_placeholders = ",".join("?" for _ in ids)
    # Keep the same canonical id (rows[0] is cluster), metadata and provenance.
    first = rows[0]
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(f"DELETE FROM links WHERE src IN ({old_placeholders}) OR dst IN ({old_placeholders})",
                   (*ids, *ids))
        db.execute("DELETE FROM memories WHERE cluster=?", (cluster,))
        db.execute(
            "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cluster, memory.BIT_READER, blob, _sha(blob), payload_hash, length,
             cluster, first["event_time"], first["added_time"], first["source"]))
        # Verify the replacement before committing.
        check = db.execute("SELECT 1 FROM memories WHERE id=? AND cluster=?", (cluster, cluster)).fetchone()
        if check is None:
            raise RuntimeError("replacement missing")


def consolidate(store_path, memory, *, apply=False, limit=None, log=print):
    path = Path(store_path).expanduser().resolve()
    uri = path.as_uri() + ("?mode=ro" if not apply else "")
    db = sqlite3.connect(uri, uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON" if not apply else "PRAGMA foreign_keys=OFF")
    stats = {"clusters": 0, "consolidated": 0, "skipped": 0, "reasons": {},
             "before_bytes": 0, "after_bytes": 0, "before_cells": 0, "cells_after": 0,
             "before_links": 0, "applied": 0}
    # Read-only path must never initialize or migrate the store.
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"memories", "links"} <= tables:
        raise SystemExit("Not a Mycelium store")
    clusters = [row[0] for row in db.execute(
        "SELECT DISTINCT cluster FROM memories ORDER BY cluster" + (" LIMIT ?" if limit else ""),
        ((limit,) if limit else ()))]
    started = time.perf_counter()
    for i, cluster in enumerate(clusters, 1):
        if i % 250 == 0:
            log(f"[{i}/{len(clusters)}] {stats}")
        result, issue = _plan_cluster(memory, db, cluster)
        stats["clusters"] += 1
        if issue:
            if issue != "already_consolidated":
                stats["skipped"] += 1
                stats["reasons"][issue] = stats["reasons"].get(issue, 0) + 1
            continue
        text, rows, blob, length, payload_hash = result
        old_weight = sum(len(row["weights"]) for row in rows)
        stats["before_bytes"] += old_weight
        stats["before_cells"] += len(rows)
        stats["after_bytes"] += len(blob)
        stats["cells_after"] += 1
        stats["before_links"] += len(rows) - 1
        stats["consolidated"] += 1
        if apply:
            _apply_cluster(db, cluster, rows, blob, length, payload_hash, memory)
            stats["applied"] += 1
    db.close()
    stats["seconds"] = round(time.perf_counter() - started, 2)
    stats["store_bytes"] = path.stat().st_size
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("store")
    parser.add_argument("--source", default=str(Path.home() / "Ninereeds/Mycelium"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--vacuum", action="store_true")
    args = parser.parse_args()
    path = Path(args.store).expanduser().resolve()
    if args.vacuum:
        if args.apply or args.limit:
            raise SystemExit("Use --vacuum alone")
        with closing(sqlite3.connect(path)) as db:
            before = path.stat().st_size
            db.execute("VACUUM")
            print(json.dumps({"vacuum": True, "before": before, "after": path.stat().st_size}))
        return
    memory = load_memory(args.source)
    stats = consolidate(path, memory, apply=args.apply, limit=args.limit,
                        log=lambda msg: print(msg, file=sys.stderr, flush=True))
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()

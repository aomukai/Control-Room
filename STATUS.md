# Status

As of 2026-12-23. Facts below were verified against the live system and the git
history; anything unverified is marked.

## Production

| Item | Value |
|---|---|
| Service | systemd **user** unit `control-room.service` (`~/.config/systemd/user/`) |
| Effective `ExecStart` | drop-in `control-room.service.d/override.conf` → `/home/aomukai/Control-Room-stable/run.sh` |
| Port | 8765 (loopback) |
| Data root | `/home/aomukai/.local/share/control-room/personal` |
| Mycelium source | `/home/aomukai/Ninereeds/Mycelium` (python taken from its `.venv`) |
| Mycelium root | `/mnt/data/mycelium/ninereeds` (`--mycelium-root` in the drop-in) |
| Granted workspace | `/home/aomukai/Control-Room` |
| Restart | `systemctl --user restart control-room` (needs `XDG_RUNTIME_DIR=/run/user/1000`, `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus`) |

**Pin and running code agree.** The unit restart that took effect at
`ActiveEnterTimestamp` 2026-12-23 17:37:59 JST picked up `stable` `56940ba`
(committed 17:25:49 JST), so the process now runs the storage series and the
sandbox-bind-mount fix, and resolves Ninereeds through
`/mnt/data/mycelium/ninereeds` (see *Mycelium relocation*).

## Branches

- `main` — development line, tip `1af1355`, **26 commits ahead of `origin/main`
  (unpushed)**. Carries the storage/remediation work (Phases 8/9A), the
  versioned-release mechanism, audits and docs.
- `stable` — the production pin, created at `d1ca21a` and advanced by cherry-pick
  only; now at `56940ba`, **17 commits past `d1ca21a`**:
  - `3f11c81`…`56940ba` — the storage series and its follow-ups: manifest layout,
    configurable root with volume guard, backup/restore, migration into the
    Mycelium directory, ownership and locking, the settings section, the read-only
    Mercury projection, portable-backup and disaster-recovery fencing, the
    receipt-gap fix, and the sandbox bind-mount reservation.
  - One live deployment: the unit was restarted at 2026-12-23 17:37:59 JST and
    now serves `56940ba` (see *Production*).
- `recovery9`, `recovery9-journal`, `recovery9-followup` — Phase 9C rehearsal,
  **local only (not pushed)**.
- `rehearsal/storage` — the Mycelium relocation candidate, **local only (not pushed)**:
  `stable` `e45a942` + the twelve storage commits `66fd015…09c2fd0` + the post-series
  storage work of `main` (`6e50f9e`, `a2d68ee`) ported onto it. Superseded: its
  contents are the storage series now on `stable`. Never deployed.
- Worktrees: `Control-Room-stable` (production pin), `Control-Room-worktrees/{issue56,mercury-uid}`,
  `cr-build`, `cr-core-ui`, `pr61w`, `recovery9/{cr,journal,next}`, `/tmp/cr-rehearsal`
  (`rehearsal/storage`).

## Verification of the deployed patch

The deployed commit is `56940ba`. All checks below were run in the
`Control-Room-stable` worktree with the interpreter from
`/home/aomukai/Ninereeds/Mycelium/.venv`; the storage suites were run with
`PYTHONPATH=..` from `personal/tests` and
`CONTROL_ROOM_MYCELIUM_SOURCE=/home/aomukai/Ninereeds/Mycelium`.

| Check | Result |
|---|---|
| `PYTHONPATH=personal python3 -B -m unittest discover -s tests` (test_ripcord, test_rollover) | 21 passed |
| `PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests -p test_active_tasks.py` | 17 passed |
| `node --test personal/tests/ide_active_tasks.test.js personal/tests/native_rollover.test.js` | 32 passed |
| `unittest test_storage_operations test_storage_relocation test_storage_adopt test_storage_cutover test_storage_migration test_storage_operator test_storage_recovery test_storage_runtime test_storage_backup test_storage_lifecycle_e2e test_storage_authority` | 112 passed, 1 skipped (the optional external Mercury client, `MERCURY_TEST_CLIENT` unset), 132 s |

The earlier `e45a942`-era results are not carried over: `rollover.py`,
`personal/tests/ide_active_tasks.test.js` and `personal/tests/test_active_tasks.py`
all changed between `d1ca21a` and `56940ba`, so those three checks were re-run rather
than assumed. No dependency changed: `requirements.txt`, `package.json*`, `setup*`
and `run.sh` are identical between `d1ca21a` and the deployed tip.

## Mycelium relocation

Milestone: move the mind stores out of the Control Room data root onto
`/mnt/data/mycelium/{ninereeds,vesta}`. Both minds are now relocated; the storage
series on `stable` (`66fd015…3dc2a8b`, cherry-picked onto `main` as `1af1355`)
performs and verifies the relocation.

| Mind | State |
|---|---|
| **Vesta** (Mercury) | **Migrated.** Root `/mnt/data/mycelium/vesta`; store `/mnt/data/mycelium/vesta/vesta/store.sqlite3` with manifest `vesta/manifest.json` (kind `control-room.mycelium`, identity Vesta `463351a7…`). Pre-migration archive `/mnt/data/mycelium/vesta/vesta/archive/legacy-20261223T080939Z.sqlite3`. Legacy source `/home/aomukai/.local/share/mercury/mycelium/59733dfb61c64179a76447754278e401.sqlite3` retained in place (sha256 `096ae66b…`). |
| **Ninereeds** (Control Room) | **Migrated 2026-12-23T08:37Z.** Root `/mnt/data/mycelium/ninereeds`; store `/mnt/data/mycelium/ninereeds/ninereeds/store.sqlite3` with manifest `ninereeds/manifest.json` (kind `control-room.mycelium`, mind id `2369150e28ed41c6b5573cfcf77e6896`, identity Ninereeds `ab5523e077954e2bb70821f59692e716`, origin `migrated`). Pre-migration archive `ninereeds/archive/legacy-20261223T083708Z.sqlite3`, digest `a9eddb4b…` — equal to the manifest's `store.integrity`, i.e. the published file is the archived snapshot. The flat store `/home/aomukai/.local/share/control-room/personal/2369150e28ed41c6b5573cfcf77e6896.sqlite3` is retained in place (sha256 `7b72d375…`) and is no longer authoritative. |

Cutover snapshot: catalog rollback copy at
`/home/aomukai/.local/share/mercury/catalog-rollback-20261223T080926Z/`
(`control-room.sqlite3` + `digests.txt`: catalog sha256 `246c19bd…`, Vesta store
sha256 `096ae66b…`). Evidence: `docs/audits/MYCELIUM-STORAGE-REMEDIATION.md`.

## Goal state

1. **Mercury** — built and running: Mycelium host on 8877, worker on 8878, started
   from the **development checkout** `/home/aomukai/Control-Room`, data root
   `/home/aomukai/.local/share/mercury/mycelium`, own units
   (`mercury-gateway`, `mercury-mycelium`, `mercury-tool-proxy`). Qualified as a
   Control Room consumer in Phase 9B. Port-vs-rewrite decision still open.
2. **Mycelium separation** — implemented, tested and **live**: `control-room.service`
   runs `56940ba` and resolves Ninereeds through `/mnt/data/mycelium/ninereeds` (see
   *Production*); Vesta (Mercury) is migrated to `/mnt/data/mycelium/vesta`. Both mind
   stores now live outside their data roots. Relocation and adoption are automated by
   `personal/storage_migration.py`, `personal/storage_recovery.py`,
   `personal/storage_operations.py`, `personal/storage_adopt.py` and the detached
   `personal/storage_cutover.py` orchestrator; the Settings UI for them is still to
   come.
3. **`workshop/`** — not established. `/home/aomukai/workshop` exists and is empty.

## Open risks

- `main`, `recovery9*` and `rehearsal/storage` are unpushed; the 16 GB rehearsal tree
  and the local history exist only on this disk.
- Both mind stores now resolve outside their data roots, so the volume guard — not the
  data root — decides whether memory is readable: `/mnt/data` (814 GB free of 916 GB)
  must stay mounted before `control-room.service` starts. A missing or substituted
  mount refuses capture and recall rather than recreating the store.
- Backup and restore stage under the data root (`D`), not under `M`: the relocation
  moves the stores but not the staging requirement, so `D` (41 GB free) still needs
  room for a pre-restore snapshot plus the staging copy — of two ~400–500 MB stores,
  the smaller of which (`D`) is the constraint.
- The pre-migration flat stores are retained under `D` as evidence
  (`2369150e…sqlite3` 396 MB, the Vesta legacy store) and are dead weight until the
  archives under `/mnt/data/mycelium/*/archive/` are proven sufficient to drop them.
- Mercury runs production duty from a development checkout, so its behaviour is not
  reproducible from a pin.
- ~19 GB of scratch outside `workshop/` (`recovery9` 16 GB,
  `mercury-partial-clone-broken` 2.7 GB, five stale worktrees) is not yet safe to
  delete while the branches are unpushed.

## Verified after the Ninereeds cutover (2026-12-23T08:37Z)
- Ninereeds relocated to `/mnt/data/mycelium/ninereeds/ninereeds/store.sqlite3` (layout
  `manifest`); legacy source retained and archived under
  `/mnt/data/mycelium/ninereeds/ninereeds/archive/`.
- Service drop-in pinned with `--mycelium-root /mnt/data/mycelium/ninereeds`; backup at
  `override.conf.bak-20261223T083643Z`.
- Verified over loopback on port 8765: roots.mycelium=/mnt/data/mycelium/ninereeds, mind
  path=/mnt/data/mycelium/ninereeds/ninereeds/store.sqlite3, archiveState=verified,
  capture persistence=True, recall=16, overall_ok=True.
- Evidence: `/tmp/nr-migration/report-20261223T083643Z.log`,
  `/tmp/nr-migration/evidence-20261223T083643Z.json`.
- The store has been written since publication (mtime 2026-12-23 20:41 JST), and the
  manifest's `store.integrity` pins the file as published — compare it against the
  archive, not against the live store.

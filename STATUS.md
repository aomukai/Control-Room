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

**Pin and running code agree.** The unit restarted at `ActiveEnterTimestamp`
2026-12-23 21:03:50 JST (Main PID 1276000, drop-in `ExecStart`
`/home/aomukai/Control-Room-stable/run.sh`). The running code is `d56e6d8`
(committed 20:57:24 JST): the storage series and its follow-ups, the ripcord and
stale-active-task fixes, the native-IDE bind-mount fix and the storage-operations
backend, resolving Ninereeds through `/mnt/data/mycelium/ninereeds` (see
*Mycelium relocation*). The published branch tip adds only this commit's
documentation, so the pin still matches the running code. The live verification of
this restart is under *Verification of the deployed patch*.

## Branches

- `main`, `stable` — **the same accepted implementation, published to GitHub**
  (`origin/main`, `origin/stable`). `stable` is the production pin: created at
  `d1ca21a`, advanced by cherry-pick through the storage series and its follow-ups
  to `d56e6d8`, plus the documentation corrections of this commit (`main` was
  re-pointed onto this tip on 2026-12-23, which also carries the rev on which the
  production restart was verified). `main`'s earlier development line (`1af1355`,
  33 commits diverging from `stable` at `d1ca21a`) is discarded: nothing was
  merged from it and it is published nowhere. Its worktree files are untouched on
  disk under `/home/aomukai/Control-Room` because Mercury runs from them.
- The two owner README edits that were already on `origin/main` before the
  re-point (`a5487b0` "Add warning for unwanted bots in README", `2770ece`
  "Remove 'Claude Code' from README.md") are preserved in this baseline's
  `README.md` rather than overwritten.
- `recovery9`, `recovery9-journal`, `recovery9-followup` — Phase 9C rehearsal,
  **local only (not pushed)**.
- `rehearsal/storage` — the Mycelium relocation candidate, **local only (not pushed)**:
  `stable` `e45a942` + the twelve storage commits `66fd015…09c2fd0` + the post-series
  storage work of the old development line (`6e50f9e`, `a2d68ee`) ported onto it.
  Superseded: its contents are the storage series now on `stable`. Never deployed.
- Worktrees: `Control-Room-stable` (production pin), `Control-Room-worktrees/{issue56,mercury-uid}`,
  `cr-build`, `cr-core-ui`, `pr61w`, `recovery9/{cr,journal,next}`, `/tmp/cr-rehearsal`
  (`rehearsal/storage`).

## Verification of the deployed patch

The production code is `d56e6d8`, deployed 2026-12-23 21:03:50 JST. The
candidate-series checks below were run in the `Control-Room-stable` worktree with
the interpreter from `/home/aomukai/Ninereeds/Mycelium/.venv`; the storage suites
were run with `PYTHONPATH=..` from `personal/tests` and
`CONTROL_ROOM_MYCELIUM_SOURCE=/home/aomukai/Ninereeds/Mycelium`. The rows marked
`d56e6d8` were run after that commit landed.

| Check | Result |
|---|---|
| `PYTHONPATH=personal python3 -B -m unittest discover -s tests` (test_ripcord, test_rollover) | 21 passed |
| `PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests -p test_active_tasks.py` | 17 passed |
| `node --test personal/tests/ide_active_tasks.test.js personal/tests/native_rollover.test.js` | 32 passed |
| `unittest test_storage_operations test_storage_relocation test_storage_adopt test_storage_cutover test_storage_migration test_storage_operator test_storage_recovery test_storage_runtime test_storage_backup test_storage_lifecycle_e2e test_storage_authority` | 112 passed, 1 skipped (the optional external Mercury client, `MERCURY_TEST_CLIENT` unset), 132 s |
| `node --test personal/tests/native_sandbox.test.js personal/tests/ide_active_tasks.test.js personal/tests/native_rollover.test.js` (`d56e6d8`) | 33 passed |
| `unittest test_agent_sandbox test_execution_backends` (`d56e6d8`) | 36 passed |

The earlier `e45a942`-era results are not carried over: `rollover.py`,
`personal/tests/ide_active_tasks.test.js` and `personal/tests/test_active_tasks.py`
all changed between `d1ca21a` and `56940ba`, so those three checks were re-run rather
than assumed. No dependency changed: `requirements.txt`, `package.json*`, `setup*`
and `run.sh` are identical between `d1ca21a` and the deployed tip.

### Live check of the 2026-12-23 21:03:50 restart

Run against the running `d56e6d8` process over loopback on port 8765, using the
host's own pairing cookie (`/tmp/nr-migration/api.py`); the browser's cookie is
untouched. `/api/storage` and `/api/storage/summary` exercised the storage status
interface.

| Check | Result |
|---|---|
| `GET /api/storage` | `roots.mycelium=/mnt/data/mycelium/ninereeds`; Ninereeds `layout=manifest` at `ninereeds/store.sqlite3`, `manifest=true`, `archiveState=verified`, `retiredSourceState=verified`, `volume.ok=true`, one mind, `incompleteSetup=[]` |
| `GET /api/storage/summary` | `version=1`, `volumeAvailable=true`, one mind, no `recoveryRequired`, `automaticScheduling=false` |
| Recall — `GET /api/mycelia/2369150e…/memories?q=migration storage` | 16 memories |
| Capture — `POST /api/mycelia/2369150e…/memories` | 201, entry `a610b64e5a354e6baeb03638f9a19715`, read back by query (probe retained) |
| Native IDE | `control-room.service` spawns its own `omp acp` child (`omp-card-e941a402…`, `--approval-mode=yolo`) plus an `omp` worker daemon; `/api/ide-runtimes` lists the configured runtimes available |
| Startup/runtime journal since the restart | 407 lines; 375×`GET 200`, 24×`POST 200`, 1×`POST 201`; one `GET 400` (21:03:55) and one `GET 404` (21:04:06), the routine browser startup misses seen at earlier restarts too; no traceback, error or 5xx |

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
   runs `d56e6d8` and resolves Ninereeds through `/mnt/data/mycelium/ninereeds` (see
   *Production*); Vesta (Mercury) is migrated to `/mnt/data/mycelium/vesta`. Both mind
   stores now live outside their data roots. Relocation and adoption are automated by
   `personal/storage_migration.py`, `personal/storage_recovery.py`,
   `personal/storage_operations.py`, `personal/storage_adopt.py` and the detached
   `personal/storage_cutover.py` orchestrator; the Settings UI for them is still to
   come.
3. **`workshop/`** — not established. `/home/aomukai/workshop` exists and is empty.

## Open risks

- `recovery9*` and `rehearsal/storage` remain local only; the 16 GB rehearsal tree
  and that history exist only on this disk. `main` and `stable` are published.
- `/home/aomukai/Control-Room` still contains the abandoned development worktree on
  disk while its `main` ref now points at the baseline, because Mercury runs from
  it; `git status` in that checkout is not meaningful until Mercury is re-homed.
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
  delete while `recovery9*`/`rehearsal/storage` are unpushed.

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

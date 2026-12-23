# TODO

Ordered. One item at a time; each is finished (implemented, tested, deployed,
verified) before the next starts. **Hold until explicitly resumed:** Mercury
development, VM qualification, filesystem cleanup.

## Landed

- **Vesta cutover (Mercury).** The authoritative Vesta store is migrated to
  `/mnt/data/mycelium/vesta` and `mercury-mycelium.service` is reconfigured with
  `--mycelium-root /mnt/data/mycelium/vesta`; recall of pre-migration memories and
  persistence across a restart are verified. Details in `STATUS.md` → *Mycelium
  relocation* and `docs/audits/MYCELIUM-STORAGE-REMEDIATION.md`.
- **Ninereeds cutover (Control Room).** Relocated to `/mnt/data/mycelium/ninereeds`
  (`ninereeds/store.sqlite3` + manifest, pre-migration archive alongside); the legacy
  flat store is retained and no longer authoritative. The service drop-in carries
  `--mycelium-root /mnt/data/mycelium/ninereeds`, and roots/paths/recall were verified
  over loopback on port 8765. Evidence: `STATUS.md` → *Verified after the Ninereeds
  cutover*.
- **Storage series deployed.** `stable` advanced to `d56e6d8`, and
  `control-room.service` restarted at 2026-12-23 21:03:50 JST serves that commit.
  The pin carries the ripcord fix, the stale-active-task fix, independent Mycelium
  storage, the migration-continuity corrections, the native-IDE bind-mount fix and
  the storage-operations backend. Recall, capture, storage status and native IDE
  execution were re-verified against the running process. Evidence: `STATUS.md` →
  *Verification of the deployed patch*.
- **Baseline published.** `main`, `origin/main` and `origin/stable` all point at
  `fc64098`, the accepted implementation; the storage-operations backend and the
  Settings storage UI now sit on local `stable` only, unpushed. The old
  development line was abandoned: nothing was merged from it. The two owner README edits already on
  `origin/main` were preserved in the baseline's `README.md`.
- **Storage-operations backend.** Relocation between independent roots (copy, verify,
  publish, switch, with the source retained), adoption of an existing Mycelium
  directory, durable single-row operation status, and a detached cutover orchestrator
  (`personal/storage_cutover.py`) that stops the unit, migrates and relocates, and
  restarts it. Interrupted relocations are discarded rather than resumed; the
  temporary qualification gates on the storage routes are gone.
- **Settings UI for the storage operations.** Local `stable` `9d69378c0b` (on the
  backend commit `e9e7299`) exposes the location block with the folder field and
  Browse, the destination check that offers Move, Create backup or Connect existing
  Mycelium, the seven-phase progress record, and the operation identity that
  survives a reload without a duplicate submission; a legacy mind is converted by
  the move the backend names, not by a plain root switch. Verified with the unit
  tests, the headless Firefox smoke test and a **real** move under a disposable
  systemd user unit whose MainPID changed while `control-room.service` stayed
  untouched. Not deployed — `control-room.service` still serves `d56e6d8`. Evidence:
  `STATUS.md` → *Settings storage UI*.

## Now

1. **Goal 3 — establish `workshop/`.** Define the layout, move worktrees, probes
   and backups under it, document it in `AGENTS.md`, and record what each entry is
   and whether it is deletable.

## Next patches (each its own deploy)

2. **Deploy the storage Settings UI.** `stable` carries `e9e7299` and `9d69378c0b`
   unpushed and undeployed; push, re-point `main`, restart `control-room.service`
   and re-verify storage status, recall and capture against the running process.
3. **Reclaim disk.** Delete `mercury-partial-clone-broken` and the Phase 9C
   rehearsal data once `recovery9*` and `rehearsal/storage` are pushed or proven
   reproducible, and drop the retained pre-migration flat stores once their archives
   are proven sufficient. Nothing is deleted before it is pushed or proven
   reproducible.

## Deferred decisions

4. **Mercury: keep the Hermes fork or rewrite.** Needs the size of the
   memory-coupling surface versus the value of the Hermes bridges, plus a decision
   on where Mercury is pinned and released.
5. **Mercury cleanup.** Retire `/home/aomukai/.hermes`, archive any unique legacy
   state, and reclaim per-profile toolchains.

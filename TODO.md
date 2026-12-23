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
- **Storage series deployed.** `stable` advanced to `56940ba` (17 commits past
  `d1ca21a`); `control-room.service` was restarted at 2026-12-23 17:37:59 JST and now
  serves that commit, so the pin and the running code agree again. The receipt-gap fix
  is cherry-picked onto `main` as `1af1355` (26 commits ahead of `origin/main`).
- **Storage-operations backend.** Relocation between independent roots (copy, verify,
  publish, switch, with the source retained), adoption of an existing Mycelium
  directory, durable single-row operation status, and a detached cutover orchestrator
  (`personal/storage_cutover.py`) that stops the unit, migrates and relocates, and
  restarts it. Interrupted relocations are discarded rather than resumed; the
  temporary qualification gates on the storage routes are gone.

## Now

1. **Push the local history.** `main` is 26 commits ahead of `origin/main`;
   `recovery9*` and `rehearsal/storage` are local only. Push before any deletion is
   considered; a rehearsal tree that exists on one disk is not a rehearsal.
2. **Settings UI for the storage operations.** Expose relocation, adoption of an
   existing Mycelium directory, the durable operation status and the detached cutover
   in Settings, over the routes and library calls the backend commit added. No new
   backend work is expected to be needed; the copy/verify/switch contract is fixed.

## Next patches (each its own deploy)

3. **Goal 3 — establish `workshop/`.** Define the layout, move worktrees, probes
   and backups under it, document it in `AGENTS.md`, and record what each entry is
   and whether it is deletable.
4. **Reclaim disk.** Delete `mercury-partial-clone-broken` and the Phase 9C
   rehearsal data once item 1 has landed, and drop the retained pre-migration flat
   stores once their archives are proven sufficient. Nothing is deleted before it is
   pushed or proven reproducible.

## Deferred decisions

5. **Mercury: keep the Hermes fork or rewrite.** Needs the size of the
   memory-coupling surface versus the value of the Hermes bridges, plus a decision
   on where Mercury is pinned and released.
6. **Mercury cleanup.** Retire `/home/aomukai/.hermes`, archive any unique legacy
   state, and reclaim per-profile toolchains.

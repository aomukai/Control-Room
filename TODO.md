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
- **Storage baseline published.** `origin/main` and `origin/stable` were advanced
  to `97bea05`, carrying the storage-operations backend and the Settings storage UI;
  local `main` alone remains at `fc64098` and still needs re-pointing (see *Next
  patches*). The old development line was abandoned: nothing was merged from it. The
  two owner README edits already on `origin/main` were preserved in the baseline's
  `README.md`. The two-column Settings redesign and the refinement were published on
  top of it later (see *Settings work published and visually accepted*).
- **Storage-operations backend.** Relocation between independent roots (copy, verify,
  publish, switch, with the source retained), adoption of an existing Mycelium
  directory, durable single-row operation status, and a detached cutover orchestrator
  (`personal/storage_cutover.py`) that stops the unit, migrates and relocates, and
  restarts it. Interrupted relocations are discarded rather than resumed; the
  temporary qualification gates on the storage routes are gone.
- **Settings UI for the storage operations.** `stable` `9d69378c0b` (on the
  backend commit `e9e7299`, both published) exposes the location block with the folder field and
  Browse, the destination check that offers Move, Create backup or Connect existing
  Mycelium, the seven-phase progress record, and the operation identity that
  survives a reload without a duplicate submission; a legacy mind is converted by
  the move the backend names, not by a plain root switch. Verified with the unit
  tests, the headless Firefox smoke test and a **real** move under a disposable
  systemd user unit whose MainPID changed while `control-room.service` stayed
  untouched. Published on `origin/stable` and `origin/main` as `9d69378c0b`, and
  live: the drop-in runs the worktree directly, so the running process serves this
  work. Evidence: `STATUS.md` → *Settings storage UI*.
- **Two-column Settings redesign.** Published as `97dc7ce`; the running
  service serves it from the worktree. Settings is a category navigation beside one
  visible category (General, Cores, Providers, Mycelium, Storage, Runtimes,
  Widgets — the last removed by the refinement below), remembered across a reload
  in `localStorage` under `control-room.settings-category.v1`; the selection lives
  in `personal/public/settings.js`, and the Memory surface plus the sidebar Memory
  and storage Manage buttons route into the Storage category through it. Built on
  the classes the shipped stylesheet already carries, with the provider form and the
  storage identifier, archive and digest lines behind disclosures. Frontend only —
  no backend, route, API or Mycelium change. Verified with the navigation and
  storage suites, the Python storage UI suites and a WebKit crawl of a disposable
  host at 1000px, 700px and 640px. Evidence: `STATUS.md` → *Two-column Settings
  redesign*.
- **Settings refinement.** Published as `71993da` and visually accepted; the running
  service serves it from the worktree. The Widgets category is gone (nav button, section,
  stylesheet rules and the `settings.js` entry), the body is no longer capped at
  720px or at the shipped 520px per-category card, and Cores, Providers, Mycelium,
  Storage and Runtimes each lay their existing subsections out in two columns, with
  a one-column fallback under 62rem. Providers and Runtimes lost a heading apiece
  and the duplicated separators. Frontend only — no backend, route, API or Mycelium
  change. Evidence: `STATUS.md` → *Settings refinement*.
- **Settings work published and visually accepted.** The two-column Settings
  redesign (`97dc7ce`) and the refinement (`71993da`) passed manual visual
  acceptance, and `origin/stable` and `origin/main` were fast-forwarded from
  `97bea05` to the documentation commit on top of `71993da`. The operator's
  23:27:17 JST restart of `control-room.service` serves it from the worktree; the
  post-restart probes confirmed the storage status, recall and capture, the native
  IDE runtimes and the Monaco assets over loopback on 8765. Evidence: `STATUS.md` →
  *Publication and post-restart health*.
- **Native personal-dashboard IDE turns deployed and operator-accepted.**
  `f7528a20de` makes a personal-dashboard host run the mind's own agentic execution and
  carry the account's session runtime (`XDG_RUNTIME_DIR`, plus the session bus when its
  socket exists) into a native launch, so `systemctl --user` works from the agent without
  reconstructing its environment; the flag survives a rollover continuation, the durable
  decision snapshot and the restart replay, while a conversation and a confined
  continuation stay confined. Loaded by Vesta's host (`mercury-mycelium.service`, MainPID
  1442306, 2026-12-24 05:51:24 JST) and accepted by the operator: Vesta's own native
  agentic turn through Discord reported Mercury's gateway PID, the systemd user-service
  status and the Git revision, then returned to conversational mode. Published on
  `origin/stable` and `origin/main`. Evidence: `STATUS.md` → *Accepted tip — native
  personal-dashboard IDE turns*.
- **Per-core context window and max output tokens deployed and published (2026-12-25).**
  A core card carries an optional context window and maximum output token count,
  persisted in the core-preset registry and applied to the wizard, direct-chat
  compaction and requests, memory processing, the generated OMP models and the
  ACP/provenance tuples; the built-in defaults remain the fallback when a card sets no
  limit. Committed as `8ba819b583` on `stable`, deployed by restarting both hosts
  (`control-room.service` MainPID 1628689, `mercury-mycelium.service` MainPID 1628681,
  2026-12-25 08:56 JST), and published on `origin/stable` and `origin/main`. Verified
  with the focused suites and the whole `personal/tests` suite (**623 passed, 150
  skipped**). Evidence: `STATUS.md` → *Per-core context window and max output tokens*.

## Now

1. **Goal 3 — establish `workshop/`.** Define the layout, move worktrees, probes
   and backups under it, document it in `AGENTS.md`, and record what each entry is
   and whether it is deletable.

## Next patches (each its own deploy)

2. **Re-point local `main`.** It carries `af37e8a` (baseline `fc64098` plus the native
   personal-dashboard execution commit) in the old development worktree, now renamed
   `/home/aomukai/Control-Room-OLD-DONT-SCOUR-FOR-CODE`; Mercury no longer runs from it,
   so `main` is free to be re-pointed at the published tip. The remote branches already
   carry the published tip.
3. **Reclaim disk.** Delete `mercury-partial-clone-broken` and the Phase 9C
   rehearsal data once `recovery9*` and `rehearsal/storage` are pushed or proven
   reproducible, and drop the retained pre-migration flat stores once their archives
   are proven sufficient. Nothing is deleted before it is pushed or proven
   reproducible.
4. **Per-mind workshop directories — deployed and operator-accepted (2026-12-24).**
   `personal/workshops.py` and `GET /api/workshop` are committed (`5c117c7`); both hosts
   were restarted the same day, so the route serves each mind its own directory and
   Mercury's turn carries Vesta's note. The detached verification verdict is **PASS
   (17/17)** (`/tmp/workshop-deploy/report.txt`; see `STATUS.md` → *Per-mind workshop
   directories*), and the operator accepted the feature for both minds: each identified
   its own workshop location, purpose and the `HOUSEHOLD.md` convention. Published on
   `origin/stable` and `origin/main`; Mercury's note ships from its `main`. No `TMPDIR`
   change — the sandbox's own `TMPDIR` stays put, so the workshop reaches the mind
   through the bootstrap note only.

## Deferred decisions

5. **Mercury: keep the Hermes fork or rewrite.** Needs the size of the
   memory-coupling surface versus the value of the Hermes bridges, plus a decision
   on where Mercury is pinned and released.
6. **Mercury cleanup.** Retire `/home/aomukai/.hermes`, archive any unique legacy
   state, and reclaim per-profile toolchains.

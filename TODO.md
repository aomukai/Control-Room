# TODO

Ordered. One item at a time; each is finished (implemented, tested, deployed,
verified) before the next starts. **Hold until explicitly resumed:** Mercury
development, VM qualification, filesystem cleanup.

## Landed

- **Reasoning-effort transmission is never a turn gate — committed locally and deployed
  (2026-12-25).**
  A turn is no longer invalidated, truncated or refused because transmission of the selected
  effort could not be confirmed. The configured level is still sent and recorded
  (`configuredEffort` + whatever `transmittedEffort`/`acknowledgedEffort` a route makes
  available; `effectiveEffort` stays `unknown`), and no default is substituted. Removed:
  `Runtime._effort_status` and both call sites, the plan proxy's `effort_conflict`/SSE early
  return and its `_allowed` clause, `ChatGPTPlan.validate_effort` and the `ask` mismatch raise,
  the processing-provider mismatch raise, the SSH `reasoningEffort` capability check, the
  native `PLAN_LEVELS`/`validate_effort` start gate and the ACP subscription-catalogue level
  gate. Fixes the operator-reported "Could not confirm transmission of the selected reasoning
  effort" failure on Oh My Pi with a pinned effort. **Deployed 2026-12-25
  (`control-room.service` MainPID 1697530, 12:00:41 JST); not published.**
  Evidence: `STATUS.md` → *Reasoning-effort transmission is never a turn gate* and
  `docs/architecture/CORE-REASONING-EFFORT.md`.

- **Reasoning effort on every card and reversible unseal — committed locally, not
  deployed (2026-12-25).** A core card may now pin a **Reasoning effort** on any route that
  names a model — an endpoint, a CLI or both — and a sealed card can be **unsealed** to edit
  it again; both reverse earlier rules. The editor offers the runtime's published vocabulary
  for CLI/IDE cards and a typed **Other…** level elsewhere, the host stores the choice and
  sends it (`reasoning_effort.level`/`chat_parameters`, Codex `_selected_effort`,
  Oh My Pi `thinking.defaultLevel`), and it never silently substitutes a default for an
  explicit level — a destination the host cannot verify is no longer refused. `unseal()`
  clears `sealed_at` under a write lock and is idempotent (`PUT
  /api/core-presets/<id>/unseal`, dashboard write); the editor gains an **Unseal core**
  button and the seal/unseal copy is corrected. This reverses the earlier "sealing is
  permanent" rule. **Not deployed and not published.** Evidence: `STATUS.md` →
  *Reasoning effort on every card and reversible unseal* and
  `docs/architecture/CORE-REASONING-EFFORT.md`.

- **Delegated roles run at their own card; sealing freezes the bindings — committed
  locally, not deployed (2026-12-25).** A binding carries its delegate card's `effort`,
  and the generated Oh My Pi profile appends `:level` to the role selector, so each
  delegate runs at its own card's model, reasoning effort and limits; the old refusal of an
  effort-carrying delegate is removed. `set_delegations()` refuses a sealed card and points
  to cloning, so a sealed card's bindings are frozen with the rest of it while a clone stays
  editable and archive still works. `GET /api/version` advertises
  `{"capabilities":{"capabilityVersion":1,"effort":{"policy":1}}}` for a trusted registry's
  client, and each delegated execution records the bound card's `configuredEffort`,
  `coreSealed`, `coreSealedAt` and `coreSealOrigin`. **Not deployed and not published.**
  Evidence: `STATUS.md` → *Delegated roles run at their own card; sealing freezes the
  bindings* and `docs/architecture/CORE-REASONING-EFFORT.md`.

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
- **Voluntary core-card sealing — committed locally, not deployed (2026-12-25).**
  A core card no longer seals itself through saving, use or cloning; it stays editable
  until the operator seals it. Saving a new card offers a non-mandatory **Seal this core?**
  popup (**Keep editable** / **Seal core**) with a **Do not show this again** preference
  (`localStorage["control-room.core-seal-prompt.v1"]`), and a permanent **Seal core**
  action stays on the card. Sealing is permanent and idempotent (`PUT
  /api/core-presets/<id>/seal`, `CorePresets.seal()`), an editable card accepts its full
  validated definition, a sealed card still freezes its connection, and a clone is a new
  editable card that leaves the original and its history intact; existing sealed cards are
  preserved. Committed on `stable`; **not deployed and not published** — Python needs a
  `control-room.service` restart, while `presets.js` loads per request from the worktree.
  Verified with the focused suites and `node --check`. Evidence: `STATUS.md` →
  *Voluntary core-card sealing*.
- **Sealing state in provenance and recalled memories — committed locally (2026-12-25).**
  Each attributed turn records whether its card was sealed at execution time: a top-level
  `coreSealed` boolean plus the card's `sealedAt`/`sealOrigin` inside `corePreset`, set by
  the card-chat, native and plan builders (native also names the card under `core`). The
  delegation path carries the delegate's seal state into each delegated experience. Recall
  excerpts now include `core`/`coreSealed` (so the mind can judge staleness) and
  `personal/omp_memory_skill.md` explains the interpretation; a projection without
  `sealedAt`, and older records, leave the state unknown, and a later seal never rewrites
  an earlier capture. **Not deployed and not published.** Verified with the focused suites
  and `node --check personal/public/app.js`. Evidence: `STATUS.md` → *Sealing state in
  execution provenance and recalled memories*.
- **Sealed cards freeze everything but the name — committed locally (2026-12-25).**
  A sealed card now keeps only its name editable: endpoint, model, CLI, internet access
  and the context-window/max-output-token limits are all frozen, and
  `CorePresets.configure()` refuses any other field on a sealed row; changing anything
  else means cloning the card. The sealed editor disables the connection and limit fields
  and its **Save** sends only a rename; the **Seal this core?** prompt, the card note and
  the README/DESIGN/AGENTS.md/index.html copy say the name alone stays editable. Revises
  the earlier rule where a sealed card's limits stayed settable. **Not deployed and not
  published.** Verified with `test_core_presets.py`, `test_workspace_card_routes.py` and
  `node --check personal/public/presets.js`. Evidence: `STATUS.md` → *Sealed cards freeze
  everything but the name*.
- **Per-card reasoning effort — integrated locally (2026-12-25).** Cherry-picked `599de8f`
  onto `stable` (`bb6db30`): a core card can pin a reasoning effort, validated against the
  endpoint or connected-account catalog at save and at every request; the wizard exposes the
  levels, unset means **Runtime default**, a sealed card freezes it, and the level rides the
  Responses/Chat Completions request, the Codex `turn/start.effort`, the plan proxy and the
  ACP `thinking.defaultLevel`. A delegated role card that carries an effort is refused
  because OMP role models cannot express it, and each run records
  `configuredEffort`/`transmittedEffort`/`acknowledgedEffort`. **Not deployed and not
  published.** Evidence: `STATUS.md` → *Per-card reasoning effort* and
  `docs/architecture/CORE-REASONING-EFFORT.md`.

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
5. **Windows CI: release `personal-host.lock` before test teardown.** Every Windows
   CI run fails with `PermissionError: [WinError 32]` during `TemporaryDirectory`
   cleanup of `personal-host.lock` (~60 tests across `test_core_registry`,
   `test_pending_decisions`, `test_delegation`, `test_memory_access`,
   `test_simple_chat`, `test_dream_recall`, `test_workspace_card_routes`,
   `test_reasoning_effort`, `test_memory_outcomes`, `test_agent_sandbox`,
   `test_workspaces`). `personal/storage_authority.py` `Authority` holds
   `self.handle` open and closes it only through a `weakref.finalize` on GC;
   Linux unlinks open files silently, so it is invisible there. Investigate
   separately; not reproducible on Linux.

## Deferred decisions

6. **Mercury: keep the Hermes fork or rewrite.** Needs the size of the
   memory-coupling surface versus the value of the Hermes bridges, plus a decision
   on where Mercury is pinned and released.
7. **Mercury cleanup.** Retire `/home/aomukai/.hermes`, archive any unique legacy
   state, and reclaim per-profile toolchains.

8. **Remove the temporary agent-stderr diagnostics.** `personal/agent_stderr.py` plus the
   `_AppServer` `stderr_path` wiring drain every launched agent's stderr into
   `<data_root>/agent-logs/<runtime>/<conversation>/` (24 h age pruning at each capture,
   2 MiB per-file cap) and append the launch's exit status when the process dies. Remove
   once the Dec-26 mid-turn termination cause is settled.

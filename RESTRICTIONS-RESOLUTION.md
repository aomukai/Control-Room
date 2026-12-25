# Restrictions resolution — Control Room

Source: `RESTRICTIONS-AUDIT.md` (174 entries, 2026-12-25). This report records the
disposition of **every** entry and the commits that carry the code and test changes on the
`stable` branch.

Disposition totals, pass 1: **Removed 5 · Resolved 11 · Deferred 3 · Recommended to keep 154 ·
Not applicable 1 (test inventory)** = 174. Pass 2 (below) resolved 27 of the entries pass 1
retained or deferred, for a final **Removed 5 · Resolved 38 · Recommended to keep 130 ·
Deferred 0 · Not applicable 1** = 174.

The governing principle, set by the task: Control Room serves the operator and never
supervises. The operator owns configuration, security and execution policy. Control Room is
the authoritative core-card source and consumers respect the whole card. Native execution
means native execution and sandboxes are optional. Workshops organise files, not
permissions. Verification establishes whether something works — it does not grant
permission. An unverified setting is not unsupported, its lack of confirmation is not an
execution failure, and a success is not invalidated because independent confirmation is
unavailable. Ask "how do we make this work?".

## Commits

| Phase | Entries | Commit |
|---|---|---|
| P1 native execution | 19, 26, 27, 125, 152 | `21df7fc` fix(native): run native turns on the operator sandbox setting alone |
| P2 workspace visibility | 106 | `f5b6b10` fix(workspaces): let the editor reach every file in a granted root |
| P3 dead gate | 54 | `89e3ed7` refactor(plan-proxy): drop the unwired memory-access 403 path |
| P4 restore digest | 89 | `2146054` fix(storage): restore an on-hand archive without an out-of-band digest |
| P5 approval display | 30 | `b919bb2` fix(native): surface every approval request instead of declining it |
| P6 conversation yolo | 31 | `dfc714d` fix(native,acp): apply the operator YOLO window to every profile |
| P7 claim ceiling | 74 | `6aba71e` fix(memory): batch a writer's claim overflow instead of slicing it away |
| P8 filesystem allowlist | 92 | `923e694` fix(storage): warn on an unsupported filesystem instead of refusing |
| P9 provider http opt-in | 109 | `a2e69ad` feat(openai-providers): allow a per-provider plaintext-http opt-in |
| P10 runtime cleanup UI | 165 | `55e1b52` feat(storage): let the operator clean up inactive runtime files |
| P11 configurable caps | 49, 107 | `fb026d1719` feat(native,workspaces): make the turn deadline and editor cap configurable |
| Audit source | — | `9a6ad10` docs: add the restrictions audit that drives the cleanup |

## Removed (5)

Machinery deleted outright; behaviour now follows the operator's own settings or the code's
real purpose.

- **19 — Frontend: native execution (sandbox-off) confirmation.** The dialog and marker that
  stood between the operator and a native turn are gone (`personal/public/native.js`,
  `personal/public/index.html`). Native execution means native execution. Commit `21df7fc`.
- **54 — Local model-transport "memory access disabled" gate is unwired (dead enforcement).**
  The duplicate 403 branch in `personal/plan_proxy.py` had no caller and shadowed the real
  capability check (entry 53). Deleted. Commit `89e3ed7`.
- **106 — Workspace paths must be visible, non-hidden, slash-free file paths.** The
  hidden/`OMIT` deny-list (`.git`, dotfiles, `node_modules`) is gone from
  `personal/workspaces.py`: the operator granted the root, so its contents are theirs. Path
  sanity (length, NUL, backslash, empty segments) stays. Commit `f5b6b10`.
- **125 — Sandbox is mandatory unless the operator explicitly acknowledges native host
  access.** The `nativeAcknowledged` / `version == 2` acknowledgement requirement is gone;
  `sandbox: false` is honoured directly. Commit `21df7fc`.
- **152 — IDE-sandbox disable needs an explicit, persisted operator confirmation.** The
  frontend consent flag is removed with 19/125/26. Commit `21df7fc`.

## Resolved (11)

Replaced by simpler behaviour or configuration; none of these now blocks the turn.

- **26 — Native execution gate (`native_allowed`).** Native turns follow the operator's
  `sandbox: false` setting directly to produce a real writable IDE workspace. The
  predecessor-native requirement and the `agentic_host`/acknowledgement conditions are
  dropped; a conversation stays bound to its grant. Commit `21df7fc`.
- **27 — A native turn is failed unless the runtime confirms the full-access policy.** A
  turn is no longer failed because the runtime's echo differs; the host records and emits a
  notice and lets the turn run. Commit `21df7fc`.
- **30 — An approval that cannot be displayed is silently declined.** The host now surfaces
  every approval request (truncated detail plus a named reason) so the operator can decide;
  only a hard, *reported* size/count cap remains. Commit `b919bb2`.
- **31 — A conversation never inherits the operator's inline YOLO shortcut.** The
  conversation carve-out is dropped: the operator's YOLO window applies uniformly across
  native and ACP profiles. Commit `dfc714d`.
- **49 — Mandatory turn deadline, timeout warnings and recovery interventions.** The turn
  deadline and its warning thresholds are operator configuration with sane defaults
  (`CONTROL_ROOM_TURN_TIMEOUT`, `CONTROL_ROOM_TURN_TIMEOUT_EXTENSION`,
  `CONTROL_ROOM_TURN_TIMEOUT_RECOVERIES`, `CONTROL_ROOM_TURN_WARNING`,
  `CONTROL_ROOM_TURN_FINAL_WARNING`). Warnings stay informational, and an exhausted budget
  no longer ends the turn behind the operator's back: reaching it emits a one-time notice and
  the runtime keeps running its turn. Only an unacknowledged Stop/cancel still ends a turn.
  Files: `personal/hooks.py`, `personal/native_runtime.py`, `personal/acp_runtime.py`.
  Commit `fb026d1719`.
- **74 — Writer claims are silently truncated at a fixed ceiling.** The writer now batches
  the overflow into a further claim instead of slicing it away. Commit `6aba71e`.
- **89 — Trusted SHA-256 digest required (independent confirmation) for restore/preview.** A
  restore/preview of an archive on hand verifies against the archive's own manifest/digest;
  an out-of-band digest is now an optional stronger anchor, not a precondition. Commit
  `2146054`.
- **92 — Filesystem allowlist; tmpfs and read-only-storage refusals.** The check warns on a
  recognised-unsupported or volatile filesystem instead of refusing, and hard-refuses only
  read-only or unmeasurable targets. Commit `923e694`.
- **107 — Workspace read/write is capped at 256 KiB and must be a regular UTF-8 text file.**
  The editor cap is operator configuration via `CONTROL_ROOM_WORKSPACE_MAX_FILE` (bytes);
  the 256 KiB default is unchanged and the error text names the configured cap. Commit `fb026d1719`.
- **109 — Remote OpenAI-compatible endpoints must be HTTPS ending in `/v1`.** A non-loopback
  `http://` endpoint is now allowed when the operator opts in for that provider (explicit
  per-provider flag, with a notice); HTTPS stays the default and malformed URLs are still
  rejected. Commit `a2e69ad`.
- **165 — Runtime cleanup permanently disabled in the UI.** The permanent client disable is
  gone: cleanup is enabled for provably-inactive items the server already guards. Commit
  `55e1b52`.

## Recommended to keep (154)

Retained as genuine constraints — security the operator chose, input validation, data
integrity, capability truth, or architecture. Grouped by the audit's blocks; every kept
entry number is listed.

### Block A — host boundary and frontend pages (kept: 1–18, 20–23)

- **1, 2** Loopback Host/Origin/Sec-Fetch-Site binding and the pairing-cookie session: these
  block cross-site and LAN reach to the operator's own host, i.e. they protect against third
  parties, not against the operator.
- **3, 4, 18, 23** Personal-dashboard write/read allowlists: a dashboard host is a
  *consumer*; the authoritative Control Room owns cores, minds, providers and storage. Keeps
  two installations from diverging.
- **5, 6** Strict request-body and query hardening: ordinary input validation.
- **7** Personal-dashboard Agentic core forced selection: a consumer respects the operator's
  selected core, with no CLI substitution.
- **8, 13, 14, 15, 16, 17** One-way profile narrowing, native config guards, grant-shape
  and granted-workspace checks, memory-access destination allowlist, explicit memory-source
  choice, per-scope ownership: validation and identity, not supervision.
- **9, 10** Continuation-ownership gate and decision value/approval-source allowlist.
- **11, 20** Irreversible-action confirmations (restore/migrate/runtime-delete; adopt/seal/
  archive/delete/discard): data integrity.
- **12** Legacy simple-chat `DELETE` refusal: stops an old cached tab erasing history.
- **21** Memory-processing consent surface: the operator's own grant decision.
- **22** Rollover support gate: honest runtime capability reporting.

### Block B — native/ACP runtime, approval, sandbox, workspaces, identity (kept: 25, 28, 29, 32–42, 43, 46, 47, 48, 50)

- **25** Mandatory Bubblewrap: genuinely required to *build* the confined path.
- **28, 29** Auto-approval eligibility plus the `decide` gate: boundary escalation
  (grant root, network) is not silently auto-approvable under YOLO — it protects the
  operator's own grant.
- **32** Unsupported-request/capability refusal: protocol integrity.
- **33** One active turn per workspace plus a global cap: concurrency correctness.
- **34** One-way profile narrowing, immutable conversation profile: architecture.
- **35, 36** A conversation's execution requires a recorded grant and binds read-only for a
  read grant; a runtime that cannot bind a workspace refuses: never silently ignore a grant.
- **37, 38, 39** Route/binding invariants (prompt-cache route), checkpoint binding and
  single-starter continuation ownership: correctness and integrity.
- **40, 44, 45** Confirmations/validations on decision and steer paths; model/endpoint/
  effort validation; ACP runtime configuration validation.
- **41, 42** Confined-path sandbox policy and canonical, outside-data-root workspaces.
- **43, 46, 47, 48** Registry core re-resolution, workbench capability truth, identity
  bridge fail-closed, mount validation fail-closed.
- **50** Native launch hardening: fixed environment and secret exclusion protect the
  operator.

### Block C — memory, recall and dreaming (kept: 51, 52, 53, 55–66, 68–73, 75, 76, 77)

- **51, 52, 55** Per-destination approval of an *external/remote* core and the per-card
  recall consent: the operator's own security decision, persisted.
- **53, 65** Recall disabled when no store is bound (capability), and the memory-access
  notice deliberately non-blocking (anti-restriction).
- **56, 57** Dream busy gate (concurrency) and no-strategy refusal (validation).
- **58, 59, 61, 62, 63, 69** Payload bounds, quality windows, wall-clock/deadline bounds,
  output validation, read-only plan/audit caps and the 16-entry recall cap.
- **60, 61** Dream scheduling is configurable with a default-off ordinary default; the
  deadline yields on a foreground touch to avoid contention.
- **64** Dream audit refuses to substitute transcript text for verified recall (correctness,
  not a permission gate).
- **66** Attached foreign snapshots stay read-only.
- **68, 85** Explicit `confirm=True` on destructive storage operations.
- **70, 71** Owner-private/outside-repo data posture and the volume-unavailable write
  refusal (integrity).
- **72, 73** Memory-processing transport restricted to SSH aliases with the core sandboxed,
  and credential-material refusal (leak prevention).
- **75, 76, 77** Offline `consolidate_cells` dry-run, association-sync opt-in write, and
  memory-processing core capability gates.

### Block D — storage, backup, migration, recovery (kept: 78–88, 90, 91, 93–100)

- **78, 79** Exclusive installation lease and the reader/exclusive lifecycle barrier.
- **80, 81** Storage identity/ownership drift refusal and agent mount reservation.
- **82, 83** Scheduler exclusive ownership and cursor validation/quarantine.
- **84** Mandatory quiescence ("finish active turns/pending starts") for a consistent
  snapshot.
- **85, 86, 87** Confirmation gates, Mycelium adoption ownership claim, and the backup
  destination ownership marker plus private-mode enforcement.
- **88, 90, 91** Portable archive format/version refusals, pre-restore snapshot and
  post-restore verification, and fresh-install-only portable recovery: data integrity.
- **93, 94, 95, 96, 100** Migration journal/evidence, relocation, recovery state, offline
  recovery and no-operation refusal: validation.
- **97, 98, 99** Hermes shared-store host-live/reclaim gate, hard-link ban with
  reflink-or-copy isolation, and detached cutover sequencing.

### Block E — cards, cores, providers, chat, identity, pairing (kept: 101–105, 108, 110–124, 126–150)

- **101, 153, 154** Sealing freezes the card's connection, limits and effort — voluntary,
  idempotent and reversible; the card-authority model.
- **102, 103, 104** Card endpoint must be a configured provider, CLI must be a registered
  runtime, and limits are validated/normalised: card authority and validation.
- **105** Delegation bindings may target only sealed, endpoint+model cards (attribution).
- **108** Workspaces may not overlap protected memory/Mycelium data (integrity).
- **110, 111** Provider key/name/model-count caps and vision-defaults-to-text (capability
  honesty).
- **112, 113** Identity bridge loopback-only with a per-turn capability, and registry cards
  routed through the local tool proxy or failing closed.
- **114, 115** Identity-bridge body/response caps and the plan-proxy model confinement.
- **116** Reasoning-effort levels are shape-checked only — already a non-gate; OpenRouter
  `require_parameters` is a routing-correctness need.
- **117, 118, 119** Custom-runtime id/executable rules, count/size caps with an
  owner-private settings file, and secret-free OMP profiles.
- **120, 121** Card-chat endpoint/model requirement and credential-material refusal.
- **122, 123, 124** Per-card memory consent, attachment caps/truncation, and narrow web
  search with a per-card internet flag (SSRF protection).
- **126, 127, 128** Owner-private pairing state, trusted-registry-only resolution, and
  registry endpoint binding/fingerprint.
- **129, 130, 131, 132** Bounded conversation grant leases and single grant path, one running
  turn per conversation with no turn-id reuse, account binding, and recall records written
  only while running (provenance).
- **133, 134** Checkpoint-decision/snapshot bounds and the capture chunk budget.
- **135–139** ChatGPT sign-in scopes/limits, JWT verification and pinned revocation,
  owner-private credential file, plan-request restrictions and import validation — the
  external provider contract plus leak prevention.
- **140, 141** OMP tunnel loopback+systemd-only and the OMP SDK/Bun requirement (capability
  truth).
- **142, 143, 144** Transcript capture hygiene, skill-file frontmatter validation, and
  deduplicated/configurable/inert-by-default notifications.
- **145, 146, 147** Mercury settings bridge loopback-only, managed-runtime deletion limited
  to provably-inactive items inside a managed root, and provider-template caps/privacy.
- **148, 149, 150** Hook lifetime caps with a bounded audit buffer, recall tool protocol
  version/ripcord caps, and the strict rollover checkpoint protocol.

### Block F — remaining frontend gates (kept: 151, 153–159, 162–164, 166–174)

- **151** Start-mind legacy-store adoption confirmation (irreversible ownership action).
- **153, 154, 155, 156** Sealed-freeze display, seal/unseal, archive and destructive
  provider/template confirms.
- **157, 158, 159** Per-card memory-consent round-trip, memory-settings save gated on
  destination approval, and new-mind setup validation.
- **162, 164** Rollover/ripcord eligibility and dreaming settings gates (UI state,
  capability).
- **163** Approval decision buttons locked while a decision is in flight (double-submit
  guard).
- **166, 167** Storage migrate/backup-now state-driven enabling and one-operation-at-a-time
  busy gate.
- **168, 169, 170, 173** Minds restore/add submit gates, workspace save/close gates with
  discard confirmation, the ineligible-scope context menu, and the settings category
  selector.
- **171, 172** Attachment size cap/inline downscale and the escaping, trust-disabled markdown
  renderer (XSS protection).
- **174** Native runtime registry busy gate (technical).

## Deferred (3)

Operator decisions; recorded rather than changed. *(All three were resolved in pass 2; see
below.)*

- **67 — Deletion of storage anomalies is disabled.** `delete_anomaly` is a permanent
  refusal; enabling operator deletion of unverifiable stores needs a decision on ownership
  and confirm semantics.
- **160 — Simple-chat send/stop/new gating (recovered / busy / no card).** Continuing a
  *recovered* transcript in place is unclear product intent.
- **161 — Conversations read-only for non-direct kinds.** Continuing imported/native/legacy
  conversations belongs to the source account/protocol.

## Additional findings

- **Entry 24 — "Tests that pin these restrictions".** Not a restriction; it is the
  enforcement-test inventory. Its items were updated or removed alongside the phases above
  (e.g. `personal/tests/test_hooks.py`, `test_timeout_recovery.py`, `test_workspaces.py`,
  `storage_settings.test.js`), so the entry is closed as *not applicable* rather than kept.
- **`STATUS.md` (~397–405).** The "Accepted tip — native personal-dashboard IDE turns" section
  still names `f7528a20de` as the accepted tip and describes the personal-dashboard agentic
  native behaviour that entry 26/7 removed. `STATUS.md` is a historical record, so it was
  left as written; a maintainer should mark it superseded.
- **`AGENTS.md` §3.** The runbook still states that Control Room "allows plain `http://` only
  for loopback; remote endpoints must use `https://`". After entry 109 a per-provider
  plaintext-http opt-in exists. The runbook text is now incomplete and should mention the
  opt-in.
- **Pre-existing test failure.** `tests.test_minds.test_set_mycelium_root_dry_run_then_commit`
  fails on `stable` independent of this work (it also fails at base `d4ea978`); it is
  unrelated to any entry here and was not touched.

## Verification

- Python (from `personal/`, `CONTROL_ROOM_MYCELIUM_SOURCE` set, `PYTHONPATH=personal`):
  `python -B -m unittest discover -s personal/tests` — the suite CI runs.
- Node: `node --test personal/tests/*.test.js` for the touched frontend tests.
- The turn-deadline and editor-cap behaviour (entry 49/107) was exercised by
  `personal/tests/test_hooks.py` and `personal/tests/test_timeout_recovery.py` (recovery,
  one-time expiry notice, no forced end) and `personal/tests/test_workspaces.py` (configured
  cap bounds reads and writes, error text names the cap, invalid values fall back).

## Pass 2

A second pass over the entries pass 1 had kept or deferred. All 27 are now resolved — the three
formerly-deferred entries (67, 160, 161) plus 24 formerly-kept entries — and the Deferred group
is empty. Same principle as pass 1: the operator owns configuration, security and execution
policy, and a recorded preference is not a gate.

| Phase | Entries | Commit |
|---|---|---|
| P12 delegation and tunnel reach | 105, 140 | `a8026f4` feat(cards): delegate from any active card and tunnel any mapped endpoint |
| P13 configurable caps | 110, 147, 171 | `62483b3` feat(caps): make the provider, template and attachment caps configurable |
| P14 uniform YOLO | 28, 29 | `4c2047d` feat(native,acp): make YOLO auto-approval uniform |
| P15 operator-owned launch and concurrency | 33, 37, 38, 50, 118 | `0c9fa1c` feat(native): make concurrency, binding and launch policy operator-owned |
| P16 informational consent and continuable transcripts | 157, 158, 160, 161 | `f0663ce` feat(chat): make memory consent informational and continue saved transcripts |
| P17 configurable memory, recall and dream limits | 51, 52, 55, 58, 59, 63, 67, 69, 72, 122, 123 | `e958bed` feat(memory): make memory, recall and dream limits operator-configurable |
| P25 docs | — | `28a8bef` docs: record the widened memory policy and the superseded IDE-turn tip |

### Resolved in pass 2 (27)

- **28 — Auto-approval eligibility contract (allowlist + boundary-escalation veto).** The
  operator's persistent YOLO window is now authoritative: it auto-approves any request the
  runtime raises, a `grantRoot`/network boundary escalation included. The host eligibility
  allowlist and the escalation veto are gone from `native_runtime.py` and `acp_runtime.py`.
  Commit `4c2047d`.
- **29 — `decide` refuses an automatic approval the host did not mark eligible.** The route's
  automatic-approval gate is dropped; `autoApprovable` stays on the wire but is always true, so
  `approval="auto"` no longer refuses. Commit `4c2047d`.
- **33 — One active turn per workspace/conversation, and a global active cap.** The global cap
  is operator configuration (`CONTROL_ROOM_MAX_ACTIVE_TURNS`, default 4); per-workspace and
  per-conversation single-turn correctness is unchanged. Commit `0c9fa1c`.
- **37 — Route/binding invariants refuse a start after identity, model or memory changes.** An
  identity or route change is recorded as provenance (`identityChanged`/`routeChanged`) and the
  turn runs under the current binding instead of being refused; a runtime thread created under a
  stale route is not resumed. Commit `0c9fa1c`.
- **38 — A continuation requires a sealed, digest-verified checkpoint bound to the exact turn.**
  A binding change (conversation, thread, execution scope, memory access) is recorded
  (`checkpointRebound`) and the continuation proceeds; the checkpoint is still verified — sealed
  rows, digest and latest complete turn. Commit `0c9fa1c`.
- **50 — Native launch hardening: fixed environment, disabled hooks/plugins, secret exclusion.**
  A native turn runs under the operator's own environment (`shell_environment_policy.inherit="all"`)
  with only the runtime's staged config home pinned; the fixed minimal environment and the
  `OPENAI_API_KEY`/`ACCESS_TOKEN` exclusion now apply to a confined turn the operator chose.
  Commit `0c9fa1c`.
- **51 — Memory-processing destination consent gate (per-role approval of an external/remote
  core).** Consent is recorded, not enforced: an unapproved or never-reviewed destination no
  longer refuses the exchange — `MemoryModels._check` refuses only a genuine binding mismatch and
  `MemoryProcessing._allowed` gates on core availability, not approval. Commit `e958bed`.
- **52 — Per-card "remember this chat" consent round-trip.** The choice is still stored per card,
  but a missing memory-processing service no longer raises; the decision is recorded and the
  destination approved only when processing exists. Commit `e958bed`.
- **55 — Dreaming requires "remembered memory access" for the card and destination.** The
  endpoint/model/destination match that refused a dream is dropped; dreaming resolves the card's
  endpoint snapshot and runs. Commit `e958bed`.
- **58 — Dream semantic phase caps which memories it will sample.** Candidate count, sample
  length and sample count read `CONTROL_ROOM_DREAM_SEMANTIC_CANDIDATES`/`_CHARS`/`_SAMPLES`
  (defaults 128/384/12) at call time. Commit `e958bed`.
- **59 — Dream associative phase window is capped.** Turn window, minimum pair count and pair cap
  read `CONTROL_ROOM_DREAM_ASSOCIATIVE_TURNS`, `CONTROL_ROOM_DREAM_ASSOCIATION_MIN` and
  `CONTROL_ROOM_DREAM_ASSOCIATION_PAIRS` (defaults 128/2/512). Commit `e958bed`.
- **63 — Dream recall is a read-only "plan" view with hard size/part caps.** The plan-size bound
  is configurable (`CONTROL_ROOM_DREAM_RECALL_PLAN_BYTES`, default 1 MiB); the 4-part capture
  protocol and read-only access stay. Commit `e958bed`.
- **67 — Deletion of storage anomalies is disabled.** *(formerly deferred)*
  `memories.delete_anomaly` now deletes a leftover or broken store on the operator's explicit
  request, returning the exact paths removed; the active mind is protected, an incomplete storage
  operation still blocks, and an unregistered manifest directory can be removed by its exact
  `path`. The Minds page gains a per-anomaly Delete action that confirms the exact path. Commit
  `e958bed`.
- **69 — Recall listing and ID validation are capped at 16 entries.** `RECENT_LIMIT`, the chat
  recall tool limit and byte budget, and the plan/tool limit read `CONTROL_ROOM_RECALL_LIMIT`,
  `CONTROL_ROOM_RECALL_TOOL_LIMIT`, `CONTROL_ROOM_RECALL_BYTE_BUDGET` and
  `CONTROL_ROOM_RECALL_PLAN_LIMIT` (defaults 16/8/8000/4). Commit `e958bed`.
- **72 — Memory-processing transport is restricted to SSH aliases and runs the OMP core in a
  sandbox.** The SSH-alias rule for a remote host stands; the core's sandbox is now an operator
  choice — `CONTROL_ROOM_MEMORY_SANDBOX=0` runs it natively under the operator's account with the
  same staged profile. Commit `e958bed`.
- **105 — Delegation bindings may target only sealed, endpoint+model cards.** A binding is its own
  row: a sealed card may point a role at any *active* delegate carrying an endpoint and model, and
  the delegate's seal state travels with the binding so a run stays attributable. Commit `a8026f4`.
- **110 — Provider key, name and model-count caps.** The key, name and model caps read
  `CONTROL_ROOM_PROVIDER_*` overrides, defaulting to the previous values. Commit `62483b3`.
- **118 — Custom runtime count/size caps and owner-private settings file.** The runtime count and
  settings-file byte caps read `CONTROL_ROOM_MAX_CUSTOM_RUNTIMES` and
  `CONTROL_ROOM_MAX_REGISTRY_BYTES`; the owner-private single-link file checks stay. Commit
  `0c9fa1c`.
- **122 — Per-card memory consent gate (writer/reviewer approval).** The per-card verdict is
  recorded and shown, but it no longer blocks the exchange: an unapproved destination runs and is
  reported. Commit `e958bed`.
- **123 — Card chat attachments are capped, truncated and image-limited.** The image count,
  per-image base64 cap, file char budget and memory-excerpt bounds read `CONTROL_ROOM_CHAT_*`
  overrides; an over-budget item is reported, never dropped silently. Commit `e958bed`.
- **140 — OMP tunnel: loopback + systemd-unit only, and the endpoint must become ready.** The
  operator's own mapping in `omp-tunnels.json` is the authorization: any listed `http`/`https`
  endpoint (local or remote) may be brought up, and an already-answering endpoint needs no
  systemd. Commit `a8026f4`.
- **147 — Provider templates are capped, private-on-disk, and name-reserved.** The file and count
  caps read `CONTROL_ROOM_PROVIDER_TEMPLATE_*` overrides; the owner-private file and reserved-name
  checks stay. Commit `62483b3`.
- **157 — Per-card memory-consent round-trip gates the simple chat and setup.** The prompt and the
  destination notice stay, but they are informational: sending is never blocked and setup is never
  diverted to Settings. Commit `f0663ce`.
- **158 — Memory-settings save gated on destination approval.** The save is an ordinary save; a
  pending approval no longer withholds the button. Commit `f0663ce`.
- **160 — Simple-chat send/stop/new gating (recovered / busy / no card).** *(formerly deferred)* A
  recovered transcript stays continuable: sending starts a fresh Control Room conversation with
  fresh context where the surface cannot append in place. Commit `f0663ce`.
- **161 — Conversations read-only for non-direct kinds.** *(formerly deferred)* Agent, imported
  and legacy transcripts stay continuable, again by starting a fresh conversation with fresh
  context. Commit `f0663ce`.
- **171 — Attachment size cap + inline-image downscale.** The client's soft caps stay in step with
  the host via `CONTROL_ROOM_ATTACHMENT_LIMITS`, and an oversized attachment is kept in the queue
  and flagged rather than silently discarded. Commit `62483b3`.

### Pass-2 accounting

27 moves: the 3 formerly-deferred entries (67, 160, 161) plus 24 formerly-kept entries (28, 29,
33, 37, 38, 50, 51, 52, 55, 58, 59, 63, 69, 72, 105, 110, 118, 122, 123, 140, 147, 157, 158, 171).

Updated totals against base `d4ea978`: **Removed 5 · Resolved 38 · Recommended to keep 130 ·
Deferred 0 · Not applicable 1 (test inventory)** = 174.

### Pass-2 verification

- Node: `node --test personal/tests/*.test.js` — 89 pass / 0 fail (covers 157, 158, 160, 161, 171).
- Python: `python -B -m unittest discover -s tests` from `personal/` (with
  `CONTROL_ROOM_MYCELIUM_SOURCE` and `PYTHONPATH` set) — 836 tests, the only non-green being the
  pre-existing `test_minds.test_set_mycelium_root_dry_run_then_commit` (red at base `d4ea978`).
  The one stale pass-2 test (`test_dream_work`, which still asserted the removed dream
  destination gate of entry 55) was updated in `2d8c7d1`.
- Docs: `AGENTS.md` and `STATUS.md` updated in `28a8bef` (per-provider plaintext-http opt-in,
  memory access as an informational notice, delegation to any active endpoint+model card, the
  superseded IDE-turn tip).

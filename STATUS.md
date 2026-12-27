# Status

As of 2026-12-25. Facts below were verified against the live system and the git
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

**The unit runs the worktree, and the operator's latest restart serves the accepted
tip.** The drop-in `ExecStart` `/home/aomukai/Control-Room-stable/run.sh` runs the
worktree directly, and the host serves each static file by reading it per request
(`personal/host.py:326`), so the process answers with whatever the worktree holds.
The latest restart, `ActiveEnterTimestamp` 2026-12-25 12:00:41 JST (Main PID 1697530),
loaded the worktree at `ea1fbdf7f9`; Python is imported once at process start, so the restart
is the load proof. An earlier restart, 2026-12-23 23:27:17 JST (Main PID 1317738), had loaded
`71993da`, confirmed by the read-only probes under *Publication and post-restart health*.

**The accepted tip is published.** `stable` carries `9d69378c0b` (the Settings
storage UI and its tests), `97dc7ce` (the two-column Settings redesign) and
`71993da` (the Settings refinement, visually accepted) plus this documentation;
`origin/stable` and `origin/main` were fast-forwarded to it from `97bea05` on
2026-12-23. The checks recorded below were nevertheless run against disposable
installations, a disposable systemd user unit and a disposable host on port 8899
rather than by driving the production service; the production surface itself was
probed read-only afterwards (see *Publication and post-restart health*).

## Reasoning-effort transmission is never a turn gate (2026-12-25)

Nothing about reasoning effort fails or truncates a turn. The host applies the configured
level and records whatever each route makes available; it never substitutes a default for an
explicit level. This reverses the verification-based enforcement added with the
effort-on-every-card change.

- **Turn status** (`personal/native_runtime.py`, `personal/acp_runtime.py`):
  `Runtime._effort_status` and both call sites are gone, so a completed turn stays completed
  whatever the route confirms about transmission; `effectiveEffort` stays `unknown`.
- **Plan proxy and direct plan** (`personal/plan_proxy.py`, `personal/chatgpt_plan.py`):
  `effort_conflict` and the SSE early return are removed and `_allowed` no longer consults it;
  a reported level is recorded as `acknowledgedEffort` beside `transmittedEffort`, and a
  differing level no longer raises. `ChatGPTPlan.validate_effort` is deleted.
- **Processing and SSH** (`personal/memory_models.py`): the processing-provider mismatch raise
  and the SSH `reasoningEffort` capability check are removed; only a missing processing model
  is refused, and `_dispatch` no longer consults the account catalogue for a level.
- **Pre-flight gates** (`personal/native_runtime.py`, `personal/acp_runtime.py`): the
  `PLAN_LEVELS`/`validate_effort` start gate and the ACP subscription-catalogue level gate are
  removed; the catalogue still shapes the offered `thinking.efforts`, but a stored level is
  never refused for being absent from it. `reasoning_effort.level` (shape) is unchanged.

Docs: `docs/architecture/CORE-REASONING-EFFORT.md` (updated).

Status: **committed locally and deployed, not published** (2026-12-25). Committed as
`ea1fbdf7f9` on `stable` (parent `045a7fff4c`), then deployed by restarting the unit — the
change is Python only, imported once at process start, so the restart is the load proof:

| Item | Value |
|---|---|
| `control-room.service` | MainPID **1697530**, `ActiveEnterTimestamp` 2026-12-25 12:00:41 JST (commit 12:00:38) |
| Loopback | `GET /` 200 on 8765 |
| Loaded code | the restart followed the `ea1fbdf` commit, and the worktree held it (`git status` clean) |

Verified before the deploy with `test_reasoning_effort.py`, `test_pending_decisions.py` and
`test_workspace_card_routes.py` (**69 passed, 1 skipped**), plus the runtime-adjacent batch
recorded in the rollover. `origin/stable` is 9 commits behind local `stable`, so this is not
published.

## Reasoning effort on every card and reversible unseal (2026-12-25)

A core card may now pin a **Reasoning effort** on any route that names a model — an
endpoint, a CLI or both — and a sealed card can be **unsealed** to edit it again. Both
reverse earlier rules; the first supersedes the "Runtime default only" row for unverified
routes, the second the "sealing is permanent" rule.

- **Effort is stored, never substituted** (`personal/reasoning_effort.py`,
  `personal/core_presets.py`): `CorePresets._validate` no longer refuses a level because the
  route is unverified; it checks only that the card names a model and that the token is a
  level (`reasoning_effort.level`, its `LEVEL` shape). `chat_parameters` sends
  `reasoning_effort` (OpenRouter: `reasoning.effort` + `provider.require_parameters`) to
  every destination, including one the host cannot verify. `PLAN_LEVELS` stays the plan
  proxy's vocabulary and `API_LEVELS` the editor's offered subset for the two documented
  hosts; `RUNTIME_LEVELS` is the CLI/IDE vocabulary.
- **CLI/IDE cards carry the level to the runtime** (`personal/native_runtime.py`,
  `personal/omp_catalog.py`, `personal/acp_runtime.py`): `Runtime._selected_effort` applies a
  card's level on the Codex profile and every route the runtime drives, and
  `_model_definition` writes a pinned level as `reasoning: true` +
  `thinking: {mode: "effort", efforts, defaultLevel}` on the generated Oh My Pi model entry.
  `AgentRuntimes` passes `card["effort"]` into `OmpCatalog.card_profile`, and
  `OmpWorkbenchRuntime._execution_metadata` returns the real effort instead of `None`.
- **Endpoint cards resolve without the CLI guard** (`personal/host.py`): an OpenAI-compatible
  card that pins an effort resolves to its own isolated OMP runtime — `native_configuration`
  returns early, mirroring the subscription-Oh-My-Pi branch — instead of falling through to
  the legacy `This CLI uses the provider and model in its own configuration` guard, which
  rejects only a provider/model/effort override on a runtime the host did not resolve from a
  card.
- **Reversible unseal** (`personal/core_presets.py`, `personal/host.py`):
  `CorePresets.unseal()` clears `sealed_at` under a write lock and is idempotent; an unknown
  id raises. `PUT /api/core-presets/<id>/unseal` is a dashboard write. Provenance already
  captured is untouched, so an earlier run is never re-described as unsealed, and a re-seal
  takes a fresh time.
- **UI** (`personal/public/presets.js`, `personal/public/index.html`): the editor shows an
  **Unseal core** button on a sealed card, the wizard's effort control offers the runtime's
  levels plus **Other…** (a free-text field) and is never hidden or disabled for lack of a
  discovered list, and the seal-prompt, seal-note and Cores settings copy say sealing is
  reversible.

Docs: `docs/architecture/CORE-REASONING-EFFORT.md`, `README.md`, `DESIGN.md`, `AGENTS.md` §5.

Status: **committed locally, not deployed and not published** (2026-12-25). A
`control-room.service` restart loads the Python; `presets.js`/`index.html` are served per
request from the worktree. Verified with `test_reasoning_effort.py`, `test_omp_catalog.py`,
`test_core_presets.py`, `test_workspace_card_routes.py`, the whole `personal/tests` discover
run and `node --test personal/tests/*.test.js`.

## Delegated roles run at their own card; sealing freezes the bindings (2026-12-25)

An Oh My Pi core card can delegate individual model roles (scout/sonic→smol, task, slow,
plan, advisor, tiny, memory, commit) to other sealed cards. Each delegate now runs at its
own card's configuration, sealing a card freezes its delegation bindings with everything
else, and Mercury's client can advertise-check before executing an effort-configured card
here.

- **Per-delegate configuration** (`personal/core_presets.py`, `personal/omp_catalog.py`): a
  delegation binding carries the delegate card's `effort` beside its endpoint, model,
  `contextWindow` and `maxTokens`. The generated Oh My Pi profile keeps those limits on the
  delegate's own model entry and writes the role selector as `providerId/model:level`, so the
  runtime's `provider/model-id[@upstream][:level]` role-model grammar applies the delegate's
  own reasoning effort to the subagent request. The former rule that refused a delegate
  carrying an effort ("Delegation cannot enforce reasoning effort") is removed.
- **Seal freezes bindings** (`personal/core_presets.py`): `set_delegations()` refuses a
  sealed card ("Saved cores are sealed. Clone this card to change its delegations."), so a
  repointed binding can never change what a sealed card runs — the same all-or-name rule the
  rest of the card follows. Clone (a new card copied from the sealed one) is editable and
  carries its own bindings; archive remains a soft hide that keeps the frozen bindings for
  lookup. Delegations are managed through the JSON API (`PUT`/`GET
  /api/core-presets/<id>/delegations`); there is no browser editor, so the seal copy naming
  delegations is the frontend surface.
- **Provenance** (`personal/acp_runtime.py`): a delegated execution records the bound card's
  own configuration and seal state — `configuredEffort`, `coreSealed`, `coreSealedAt` and
  `coreSealOrigin` — beside the runtime-observed model. When a role ran on the parent card the
  keys are absent (never guessed), so a reader never sees an invented setting.
- **Capability advert** (`personal/host.py`): `GET /api/version` answers
  `{"capabilities": {"capabilityVersion": 1, "effort": {"policy": 1}}}`, the minimal proof a
  trusted registry's client needs before it will select and execute an effort-configured card
  on this host. `GET`-only; a non-`GET` is answered like any other unknown read route.

Docs: `docs/architecture/CORE-REASONING-EFFORT.md` (updated), this section; `README.md`,
`DESIGN.md` and `AGENTS.md` §5 name the delegation freeze.

Status: **committed locally, not deployed and not published** (2026-12-25). Python is imported
once at process start, so a `control-room.service` restart loads it; `presets.js` and
`index.html` are served per request from the worktree (`personal/host.py:326`). Verified with
the whole `personal/tests` discover run (`PYTHONPATH=personal .venv/bin/python -B -m unittest
discover -s personal/tests`: **803 tests, 153 skipped, 0 failures**), the whole `node --test
personal/tests/*.test.js` run (**82 passed**) and `node --check personal/public/presets.js`.
The delegation path is exercised at the generated-profile boundary, not against a live Oh My Pi
upstream request (see `docs/architecture/CORE-REASONING-EFFORT.md`).

## Per-core context window and max output tokens (2026-12-25)

A core card can now carry a **context window** and a **maximum output token** count.
Both are optional; a card without them keeps the built-in defaults, so nothing that
was saved before this change changes behaviour. A card saved through the wizard, a
clone, and a card projected from a registry entry all carry the limits.

Where each limit is applied:

- **Stored per card** in the core-preset registry (`personal/core_presets.py`): the
  `context_window` and `max_tokens` columns are added in place by `_limits_schema`
  (NULL = "use the runtime default"); `configure()` sets `name`, `contextWindow` and
  `maxTokens` on a sealed card and refuses any other field with the existing sealed
  message; `create()`/clone carry the limits through.
- **API** (`personal/host.py`): `POST /api/presets` accepts `contextWindow`/`maxTokens`;
  `PUT /api/presets/<id>` forwards `name`/`contextWindow`/`maxTokens` (and the full field
  set, so a body naming a frozen field is refused) to `presets.configure`.
- **Wizard** (`personal/public/presets.js`): step 3 gains a context-window and a
  max-output-tokens field, prefilled and editable on a sealed card, saved by the card's
  `PUT`.
- **Direct chat** (`personal/simple_chat.py`): the card's context window drives the
  compaction threshold (`3 * contextWindow // 4` when set, else the existing env
  default) and its max output tokens are sent on the summary and answer requests.
- **Memory processing** (`personal/memory_models.py`): a card's max output tokens are
  sent as `max_tokens` on the Chat Completions payload.
- **Generated OMP models** (`personal/omp_catalog.py`): `_model_definition` overrides
  `DEFAULT_MODEL`'s context window and max output tokens with the card's own, so the
  generated `models.yml`/model dicts carry them; `None` keeps the default.
- **Registry projection** (`personal/core_registry.py`): a registry card's limits are
  projected into the local card; **ACP options** (`personal/acp_runtime.py`) and the
  **provenance/resume core-preset tuple** (`personal/native_runtime.py`) carry them too.

Status: **deployed and published** (2026-12-25). Committed as `8ba819b583` on `stable`
(parent `c95ace3`), then deployed by restarting both hosts — Python is imported once at
process start, so a restart is what loads it:

| Item | Value |
|---|---|
| `control-room.service` (Ninereeds, 8765) | MainPID **1628689**, started 2026-12-25 08:56:05 JST (was 1481171) |
| `mercury-mycelium.service` (Vesta, 8877) | MainPID **1628681**, started 2026-12-25 08:56:03 JST (was 1478915) |
| Loopback | `GET /` 200 on 8765 and 8877 |
| Loaded code | both serve `GET /presets.js` byte-identical to the `8ba819b` blob (`sha256 3c932c7b…`) |

The `/api/core-presets` routes require browser pairing, so the API was not driven over
loopback; the restart-with-worktree-on-disk evidence above is the load proof. Verified
before the deploy with the focused suites (`test_core_presets.py`, `test_omp_catalog.py`,
`test_simple_chat.py`, `test_workspace_card_routes.py`, `test_core_registry.py`) and the
whole `personal/tests` suite: **623 passed, 150 skipped**; `node --check
personal/public/presets.js` passes. Published: `origin/stable` and `origin/main` were
both fast-forwarded from `c95ace3` to `8ba819b583` (local `main` was not touched — it
still points at `af37e8a` in the old worktree; see *Branches*).

## Voluntary core-card sealing (2026-12-25)

A core card no longer seals itself. Saving, using and cloning a card all leave it
**editable**: its endpoint, model, CLI and internet access stay changeable until the
operator seals it on purpose. Sealing is unchanged where it already mattered — a
**sealed** card still freezes its connection, so every run and memory stays attributed
to the model and settings that produced it, and existing sealed cards and their history
are untouched.

Where the behaviour lives:

- **Store** (`personal/core_presets.py`): `create()` no longer writes `sealed_at`; a new
  card and a clone (`parentId`) start editable. `configure()` now validates an unsealed
  card exactly as `create()` does, so its whole connection may change; a sealed card keeps
  the old rule (only `name`, `contextWindow`, `maxTokens`, anything else refused with the
  existing sealed message). New `seal()` sets `sealed_at` with `COALESCE`, so it is
  idempotent and permanent — a retried seal keeps the original time and no accepted change
  can undo it. `_preset()` reports `sealOrigin` `seal`/`migration` for a sealed row and
  `null` for an editable one. The migration that seals legacy rows is unchanged.
- **API** (`personal/host.py`): new `PUT /api/core-presets/<id>/seal` (`SEAL_ROUTE`), listed
  in `DASHBOARD_WRITES`; the existing `PUT /api/core-presets/<id>` forwards the full body, so
  an editable card saves its connection and a sealed card is still refused a frozen field.
- **Wizard** (`personal/public/presets.js`): after a card is created the operator is asked
  once — **Seal this core?** with **Keep editable** / **Seal core** and a **Do not show this
  again** checkbox persisted under `localStorage["control-room.core-seal-prompt.v1"]`. The
  editor carries a permanent **Seal core** button (with a confirm) so sealing stays reachable
  when the prompt is dismissed; a sealed card's button is hidden and the card repaints sealed.
  The card list and editor show **Editable core** vs **Sealed core**; a clone is a new
  editable card, the original unchanged.

Docs kept truthful: `README.md`, `AGENTS.md` §5 and the Core-cards status line in
`personal/public/index.html` now say a card stays editable until sealed.

Status: **committed locally, not deployed and not published** (2026-12-25). Python is
imported once at process start, so the seal route loads on the next
`systemctl --user restart control-room`; `presets.js` is served per request from the
worktree (`personal/host.py:326`), so it loads on the next page load without a restart.

Verified before the commit with the focused suites
(`test_core_presets.py`, `test_workspace_card_routes.py`, `test_core_registry.py`,
`test_openai_provider.py`) and `node --check personal/public/presets.js`. The new
`VoluntarySealTest` covers a new card staying editable, an editable card accepting a full
definition, sealing freezing the connection but not the name or limits, seal idempotence
and permanence, cloning a sealed card to an editable copy, and the migration keeping
existing sealed rows.

### Sealing state in execution provenance and recalled memories (2026-12-25)

Because a card can be sealed *after* a run was recorded, each experience now carries the
producing card's seal state **at execution time**, so a later reader can tell whether an
evaluation may be stale:

- **Provenance** (`personal/simple_chat.py`, `personal/native_runtime.py`,
  `personal/conversations.py`): an attributed turn records a top-level `coreSealed`
  boolean and, inside `corePreset`, the card's `sealedAt` and `sealOrigin`. The card-chat
  and native builders and the plan path all set it. A native card run now also names the
  card under `core` (it previously carried only the runtime name), so attribution is
  uniform across the card, native and delegation paths. `record_provenance` keeps a key
  only when its value is present, so a projection without `sealedAt` leaves the state
  **unknown** rather than guessing `false`.
- **Delegation** (`personal/core_presets.py`, `personal/acp_runtime.py`):
  `delegation_bindings()` carries the delegate's `sealedAt`/`sealOrigin`, and a delegated
  execution records `coreSealed` from the bound card. When a role runs on the parent card
  its state is unknown and the key is absent.
- **Recall** (`personal/memories.py`): `EXCERPT_PROVENANCE` now admits `core` and
  `coreSealed`, so a recalled excerpt names the card and whether it was sealed when the
  memory was captured; `inspect` still returns the full snapshot. `personal/omp_memory_skill.md`
  tells the mind that an unsealed-at-capture evaluation may no longer describe the current
  card, that sealing never rewrites an earlier record, and that an absent key is unknown.
  The UI's provenance block (`personal/public/app.js`) shows a **Core seal** row.
- **Immutability:** sealing edits the card, never stored provenance — a memory keeps the
  snapshot taken at capture, so a later seal cannot retroactively change an earlier
  observation.

Status: **committed locally, not deployed and not published** (2026-12-25). Verified with
the focused suites (`test_simple_chat.py`, `test_core_registry.py`, `test_core_presets.py`,
`test_delegation.py`, `test_memory_associations.py` against
`CONTROL_ROOM_MYCELIUM_SOURCE=/home/aomukai/Ninereeds/Mycelium`) and `node --check
personal/public/app.js`. The memory-excerpt test exercises a real `Library.capture` →
`Library.memories` round trip, including an unknown seal key and a reopen that proves the
earlier capture's state survives.

### Sealed cards freeze everything but the name (2026-12-25)

Sealing is now all-or-name: a sealed card keeps only its **name** editable. Endpoint,
model, CLI, internet access and the context-window / max-output-token limits are all
frozen, so each run stays attributable to one model and one set of limits. To change
anything else, **clone** the card — the clone is a new editable copy.

- **Store** (`personal/core_presets.py`): `MUTABLE_FIELDS` is `{"name"}`; `configure()`
  refuses any other field on a sealed row with the existing sealed message. `rename()`,
  `archive()`, `seal()` and cloning are unchanged.
- **Wizard** (`personal/public/presets.js`): a sealed card disables the connection **and**
  the two limit fields, enables **Save** only when its name changed, and sends `{name}`.
  The **Seal this core?** prompt and the card note now say only the name stays editable.
- **Copy** (`README.md`, `DESIGN.md`, `AGENTS.md` §5, `personal/public/index.html`): sealing
  freezes the card, not just its connection.

This revises the two earlier 2026-12-25 entries (*Per-core context window and max output
tokens*, *Voluntary core-card sealing*): a sealed card's limits are no longer settable.

Status: **committed locally, not deployed and not published** (2026-12-25). Verified with
`test_core_presets.py` and `test_workspace_card_routes.py` (the sealed-card and limits
cases) and `node --check personal/public/presets.js`.

## Per-card reasoning effort (2026-12-25)

A core card can pin a **reasoning effort** for its model. It is optional: a card left at
**Runtime default** stores SQL NULL and omits the host override, so a runtime keeps its own
behaviour. The wizard offers only the levels the resolved route advertises, the host
applies the stored selection without re-verifying it against a catalogue or the route, and
**Seal** freezes it like the rest of the card (an unsealed card keeps it editable, matching
sealing-everything-but-the-name).

- **Policy** (`personal/reasoning_effort.py`, new): one host-side table the editor reads and
  the store enforces. `PLAN_LEVELS` gives the ChatGPT-plan levels per CLI (Codex
  `none`…`xhigh`, Oh My Pi `minimal`…`xhigh`); `API_LEVELS` gives `low`/`medium`/`high` for
  the documented API subset (`o3`, `o4-mini`, `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5.1`,
  `gpt-5.2`, `gpt-5.4`) at `https://api.openai.com/v1` and the `openai/`-prefixed models at
  OpenRouter. `chat_parameters()` is the single Chat Completions encoder — `reasoning_effort`
  for OpenAI, `reasoning.effort` plus `provider.require_parameters=true` for OpenRouter, and a
  refusal for any other endpoint/model.
- **Store** (`personal/core_presets.py`): the `effort` column is added in place by the existing
  schema step (second check under the write lock); `FIELDS` gains `effort` and `_validate`
  returns it as the ninth value — checking only the level's shape (`reasoning_effort.level`),
  since whether a CLI or provider honours it is not decided at save time and is never re-verified
  against a catalogue. `configure()`/`create()` write it and
  `_preset()` returns it; the sealed rule is unchanged (`MUTABLE_FIELDS == {"name"}`), so effort
  is frozen at seal. A **delegated** role card whose card carries an effort is refused —
  `delegation_bindings()` stays at its original key set because OMP role models cannot express
  per-role effort.
- **Routes** (`personal/host.py`): `GET /api/core-presets` returns `effortPolicy` beside the
  cards; the card create/update body and `IDE_CORE_FIELDS` carry `effort`; the native route
  builder threads it into the runtime.
- **Wizard** (`personal/public/presets.js`): a **Reasoning effort** selector beside the model,
  populated from `effortPolicy`, flagging an unavailable stored value, and disabled only on a
  **sealed** card. The card face and tooltip show the effort or **Runtime default**.
- **Inference** (`personal/simple_chat.py`, `personal/chatgpt_plan.py`, `personal/plan_proxy.py`,
  `personal/memory_models.py`, `personal/acp_runtime.py`, `personal/native_runtime.py`): the level
  rides `reasoning_effort` / `reasoning.effort` on direct Responses and Chat Completions,
  `turn/start.effort` for Codex (plus `-c model_reasoning_effort`), the per-turn plan proxy's
  upstream request, and the ACP `thinking.defaultLevel`. A card's effort is part of the native
  route key, so a different effort cannot reuse a bound thread.
- **Evidence** (`personal/conversations.py`, `personal/memories.py`, `personal/native_runtime.py`):
  a run records `configuredEffort`, `transmittedEffort` (recorded at response-open for HTTP
  adapters, after the proxy writes upstream) and `acknowledgedEffort` (only when the provider
  reports it; a missing or different value is recorded as evidence alone and never fails the
  turn). `effectiveEffort` stays `unknown`. Recall's
  `EXCERPT_PROVENANCE` admits the new keys.
- **Registry** (`personal/core_registry.py`): `effort` joins `SNAPSHOT_FIELDS` and the execution
  digest. The default five-field digest is unchanged; an explicit card adds the sixth field, so
  an external consumer computing the old digest must adopt it before selecting explicit cards by
  reference.

Docs: `docs/architecture/CORE-REASONING-EFFORT.md` (from the commit) and this section;
`README.md`, `DESIGN.md` and `AGENTS.md` §5 mention the per-card effort. Mercury was unchanged.

Status: **integrated locally, not deployed and not published** (2026-12-25). Cherry-picked
`599de8f` onto `stable` (`bb6db30`, over the sealing work and the per-core limits). Python is
imported once at process start, so a `control-room.service` restart loads it; `presets.js` and
`app.js` are served per request from the worktree (`personal/host.py:326`).

Verified before the commit: `node --check` on `presets.js` and `app.js`; the whole `node --test
personal/tests/*.test.js` run (82 passed); the whole `personal/tests` discover run — **797 tests,
2 skipped, one pre-existing failure** (`test_minds.MindsTest.test_set_mycelium_root_dry_run_then_commit`,
which fails identically at `bb6db30`: `set_mycelium_root` refuses only relocation into the data
directory, not the stranded-mind case the test expects, and neither the test nor that code was
touched here); and `personal/tests/effort_firefox.py` against a real disposable Firefox and paired
host (card creation, the unsupported-model refusal, reload, list display, and an editable
reselection that still shows `low`). The focused suites (`test_core_presets.py`,
`test_reasoning_effort.py`, `test_simple_chat.py`, `test_native_workbench.py`,
`test_pending_decisions.py`, `test_workspace_card_routes.py`, `test_delegation.py`,
`test_core_registry.py`) passed earlier and are contained in the discover run. The merge resolved
22 conflict blocks across the sealing and limits work; the sentinel `grep '^<<<<<<<'` found
nothing and every touched Python file compiles.

## Accepted tip — native personal-dashboard IDE turns (2026-12-24)

> **Superseded (2026-12-25).** The restrictions cleanup removed this special case: a
> personal-dashboard host is no longer singled out, and the `agentic_host` /
> acknowledgement conditions are gone. Native execution now follows the operator's
> `sandbox: false` setting uniformly, and a native launch carries the operator's ordinary
> environment (entries 19, 26, 27, 50, 125; commits `21df7fc`, `95c7b03` and pass 2).
> See `RESTRICTIONS-RESOLUTION.md`.

The accepted tip is `f7528a20de` — *feat(sandbox): run a personal dashboard's IDE turns
natively* — on top of `e9ed537` (the per-card memory notice). A personal-dashboard host
now runs the mind's own agentic execution, so its granted IDE turns run natively on the
host account whatever the install-wide sandbox setting says, and a native launch carries
the account's session runtime (`XDG_RUNTIME_DIR`, and the session bus when its socket
exists) so `systemctl --user` works without the agent reconstructing its environment. The
flag survives a rollover continuation, the durable decision snapshot and the answer path
that replays it after a restart; a conversation and a confined continuation stay confined.
`personal/agent_sandbox.py`, `personal/host.py` and `personal/native_runtime.py` plus their
tests; frontend untouched.

| Item | Value |
|---|---|
| Accepted code commit | `f7528a20de`, 2026-12-24 05:48:58 JST, parent `e9ed537` |
| Vesta's host (loads it) | `mercury-mycelium.service`, MainPID **1442306**, started 2026-12-24 05:51:24 JST — `/home/aomukai/Control-Room-stable/personal/host.py --port 8877 … --mycelium-root /mnt/data/mycelium/vesta` |
| Ninereeds' own host | `control-room.service`, MainPID 1363626, started 2026-12-24 02:38:20 JST — **unchanged**, so its imported Python predates `f7528a20de`; only its static files are read per request (`personal/host.py:326`) |
| Mercury gateway | `mercury-gateway.service`, MainPID 1427381, started 2026-12-24 05:08:34 JST |
| Loopback | `GET /` 200 on 8765 (Ninereeds) and 8877 (Vesta) |

Python modules are imported once at process start — `personal/host.py` has no reload path —
so the 05:51:24 start of Vesta's host is what loaded `f7528a20de`.

### Operator acceptance (2026-12-24)

Accepted by the operator: Vesta, driven through Discord, ran her own native agentic
execution on her personal-dashboard host — the `f7528a20de` native launch, session runtime
included — and correctly reported Mercury's gateway PID, the systemd **user**-service
status and the Git revision, then returned to conversational mode on its own.

### Publication (2026-12-24)

`origin/stable` and `origin/main` were fast-forwarded from `e9ed537` to this documentation
commit on top of `f7528a20de`, so both remote branches resolve to the same accepted
revision. Local `main` was not touched.

## Branches

- `main`, `stable` — `stable` is the production pin: created at `d1ca21a`,
  advanced by cherry-pick through the storage series and its follow-ups to
  `d56e6d8`, plus the documentation corrections that re-pointed `main` onto it on
  2026-12-23, then the two Settings commits `97dc7ce` (the two-column redesign) and
  `71993da` (the refinement, visually accepted). **The tip then published was that
  documentation commit** — on top of `71993da` — and `origin/stable` and
  `origin/main` were both fast-forwarded to it from `97bea05` on 2026-12-23, so the
  storage-operations backend, the storage Settings UI, both Settings commits and that
  documentation are published. The tip has since advanced to `f7528a20de` plus
  documentation (see *Accepted tip — native personal-dashboard IDE turns*), and then to
  `8ba819b583` (the per-core context window and max output tokens feature plus its
  documentation; see that section). Local `main`
  points at `af37e8a` — the earlier baseline `fc64098` plus the native personal-dashboard
  execution commit — in the old development worktree, now renamed
  `/home/aomukai/Control-Room-OLD-DONT-SCOUR-FOR-CODE`; it is not the production branch:
  `stable` carries production. `main`'s earlier
  development line (`1af1355`, 33 commits diverging from `stable` at `d1ca21a`) is
  discarded: nothing was merged from it and it is published nowhere. Mercury no longer
  runs from that worktree; it runs from `/home/aomukai/mercury` (see *Goal state*).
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

The rows below are the candidate-series checks as they stood when `d56e6d8` was
deployed on 2026-12-23 21:03:50 JST; the production code is now `71993da`, the last
code commit of the published tip, which carries only documentation above it (see
*Publication and post-restart health*). They were run in the
`Control-Room-stable` worktree with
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

### Settings storage UI (branch `stable` `9d69378c0b`, published; served from the worktree)

The storage Settings interface: the location block with the folder field and
Browse, the folder browser, the move/backup/connect dialog, the seven-phase
progress record, and the recovery behaviour around a real host restart. Run in
`Control-Room-stable` after the last edit of each file, against disposable data
roots; the production service was never the subject of a move.

| Check | Result |
|---|---|
| `node --test personal/tests/storage_settings.test.js` | 14 passed — dialogs, destination check, phase mapping, duplicate-submission refusal, resume after reload, disconnection, expired record |
| `PYTHONPATH=personal … -m unittest tests.test_storage_ui tests.test_storage_cutover tests.test_storage_relocation` | 24 passed — the real `index.html` outline (location block, browse/move/progress dialogs, no `migration-plan`, no qualification wording), the transient unit's `--working-directory`/`--setenv=PYTHONPATH`, relocation |
| `TMPDIR=/tmp/nr-prov … -B personal/tests/storage_firefox.py` | Passed — headless Firefox against a disposable host on port 0: onboarding, the storage settings, recall, backup, runtime panel, Browse into a private folder, destination check, and the move dialog (cancelled, never taken) |
| `XDG_RUNTIME_DIR=/run/user/1000 TMPDIR=/tmp/nr-prov … -B personal/tests/storage_host_restart.py` | Passed — a disposable systemd user unit `cr-storage-proof` on a private data root, driven through a **real** Move: `MainPID 1293951 → 1294478` (the move stopped and started it), all four reported steps `done` (`stop`, `relocate`, `migrate`, `start`) with the interface following all seven phases, the page reloading itself only after the restarted host reported the new root, and `control-room.service` MainPID `1276000` unchanged on both sides |
| Post-proof state | `~/.config/systemd/user/cr-storage-proof.service` removed; `systemctl --user list-unit-files 'cr-*'` lists none; `control-room.service` still `active`, MainPID 1276000 |

Two bugs the proof itself caught and fixed in the test plumbing: the systemd user
manager reads the **account's** `~/.config/systemd/user`, not the agent session's
remapped `HOME`, so the unit directory is derived from the password database; and
Marionette runs every `ExecuteScript` in its own sandbox, so the post-reload
verification parks its fetched payload on the document rather than on a window
global.

### Two-column Settings redesign (branch `stable`, published; served from the worktree)

Settings is now a category navigation beside one visible category, in the order
General, Cores, Providers, Mycelium, Storage, Runtimes (the Widgets category the
redesign first carried was removed by the refinement below). It is built on
the classes the shipped stylesheet already carries — `.settings-layout`,
`.settings-nav`, `.settings-nav-list`, `.settings-nav-item(.active)`,
`.settings-main`, `.settings-content`, `.settings-section(.active)` and its own
`@media (max-width: 700px)` one-column rule — instead of a second convention:
the first attempt appended a `.settings-layout { display: grid; … }` block that
never applied, because `#settings-view .settings-layout` in
`personal/public/original/styles.css` (id plus class, `display: flex`) outranks a
bare class selector. `personal/public/settings.js` owns the selection, keeps it in
`localStorage` under `control-room.settings-category.v1`, reopens it whenever
Settings is entered and announces it as `settings-category-change`;
`app.js` reads it through `window.settingsCategory()` for the Memory surface and
routes the sidebar Memory button, `storage.js` routes its Manage button, into the
Storage category. Progressive disclosure: the provider form starts hidden behind
Add provider (revealed and dismissed with Cancel, cancellation also on the Edit
path) and the storage identifiers, archive inventory and recovery digest moved
into `<details>`. Frontend only — no backend, route, API or Mycelium change.

Every check below was run in `Control-Room-stable` after the last edit of each
file. The browser crawl drove the disposable host on port 8899
(`/tmp/crscratch/data`, mind “Scratch”) with WebKit; the production service and the
production data root were never touched.

| Check | Result |
|---|---|
| `node --check personal/public/settings.js personal/public/openai-providers.js` | clean |
| `node --test personal/tests/settings_navigation.test.js personal/tests/storage_settings.test.js personal/tests/dreaming.test.js personal/tests/personal_dashboard.test.js` | 45 passed, 0 failed (12 of them the navigation suite) |
| `PYTHONPATH=personal … -m unittest tests.test_storage_ui tests.test_storage_operator` | 15 passed, 1 skipped (the optional external Mercury client, `MERCURY_TEST_CLIENT` unset) |
| HTML parse of `personal/public/index.html` (tag balance and outline) | no unclosed or mismatched tag; one `settings-nav`, one `settings-main`, six nav items, six sections |
| Browser, 1000px | two columns: nav 240px left of `.settings-main` (696px, `overflow-y: auto`); `.settings-layout` computes `display:flex`; document has no horizontal overflow; `.settings-content` capped at 720px then, widened by the refinement below |
| Browser, 700px and 640px | one column: the nav sits above the content, full width, items wrapped; still no horizontal overflow and no clipped control |
| Browser, selection | exactly one `.settings-nav-item.active` and exactly one visible `.settings-section` at all times, `aria-current="true"`/`aria-pressed="true"` on the active item, which is the visually distinct one (background `rgb(57,69,83)` against `rgb(45,52,62)` for the rest, white text, accent border) |
| Browser, keyboard | from General: ArrowUp → Runtimes (wrap), ArrowDown → General, End → Runtimes, ArrowRight → General (wrap), Home → General, ArrowLeft → Runtimes; focus follows the selection each time |
| Browser, all six categories | each click reveals exactly one section with its own title and its own controls (the section-scoped controls counted at the redesign were General 1, Cores 6, Providers 11, Mycelium 21, Storage 35, Runtimes 9 and Widgets 12, gone with its section), the others stay hidden |
| Browser, persistence | Providers selected → reload → Settings reopened on Providers with the stored key still `providers` |
| Browser, disclosure | provider form hidden, Add provider reveals it plus Cancel and focuses the name field, Cancel hides both again |
| Browser, Memory round-trip | `#btn-explorer-compendium` → Settings on the Storage category with the Memories tab visible and `aria-selected`; `#btn-open-settings` returns to Settings, where the pre-existing rule resets the storage tab to Minds while the Memories surface is active (unchanged from the shipped behaviour) |
| Browser, console and network | console errors `[]`; 148 requests observed, none failed, none 4xx/5xx |

### Settings refinement (branch `stable`, published; served from the worktree)

The Widgets category is gone: nav button, section, its stylesheet rules and the
`settings.js` entry. The content body no longer inherits the shipped 520px cap on
each category card, nor the 720px cap: `#settings-view .settings-section` is
released to `max-width: none` and `.settings-content` runs at `max-width: 87.5rem`
with `padding: 1.4rem clamp(1rem, 2.5vw, 2.5rem) 2rem`, so a category fills the
body instead of a narrow column. Cores, Providers, Mycelium, Storage and Runtimes
each put their existing subsections into `.settings-columns`, a two-column grid
(`1.25rem 2.25rem` gap) that collapses to one column at `<=62rem`. Providers and
Runtimes lost a heading each and the duplicated separators. Frontend only — no
backend, route, API or Mycelium change.

Deliberate behaviour change: Widgets carried the only `[data-widget]` controls, so
`app.js`'s `applyWidgets()` no longer applies a saved hidden/width layout (the
saved per-view order is still applied) and the Agent activity toggle is gone; the
remaining Memory panels keep the same half-width grid as before.

Every check below was run in `Control-Room-stable` after the last edit of each
file. The browser measurements are from WebKit on the disposable host on port 8899
(`/tmp/crscratch/data`, mind “Scratch”); the crawl did not drive the production
service or its data root, which the running process serves from the worktree.

| Check | Result |
|---|---|
| `node --check personal/public/settings.js personal/public/app.js personal/public/native.js personal/public/storage.js` | clean |
| `node --test personal/tests/settings_navigation.test.js personal/tests/storage_settings.test.js personal/tests/dreaming.test.js personal/tests/personal_dashboard.test.js` | 45 passed, 0 failed |
| `PYTHONPATH=personal CONTROL_ROOM_MYCELIUM_SOURCE=/home/aomukai/Ninereeds/Mycelium … -m unittest tests.test_storage_ui tests.test_storage_operator` | 15 passed, 1 skipped (the optional external Mercury client) |
| HTML tag balance over `div/section/details/form/fieldset/ul/li`, and ids | no unclosed or mismatched tag; no duplicate id; nav and sections are exactly general, cores, providers, mycelium, storage, runtimes |
| Browser, 1440x900, every category | `scrollHeight == clientHeight` (no overflow) where the baseline overflowed by 235px (Providers) and 496px (Mycelium); two 500px columns inside a 1066px card in a 1136px body |
| Browser, 1000x700 | two 290px columns; only Mycelium scrolls (265px) and nothing is clipped |
| Browser, 800x700 | the columns collapse to one 462px column |
| Browser, control bounds | no control in any category lies outside the content box |
| Browser, Storage Memories tab | still renders remember/recall/ask |
| Browser, screenshot review | two columns per category, Widgets absent from the nav, provider catalogue collapsed, no double separators; console has no entries and no page error |

## Publication and post-restart health

The operator restarted `control-room.service` at 2026-12-23 23:27:17 JST (Main PID
1317738, the `Control-Room-stable` worktree at `71993da`). Every probe below was
run read-only over loopback on port 8765 against that running process, using the
host's own pairing cookie (`/tmp/nr-migration/api.py`); the browser's cookie was
untouched. The only mutation is the capture probe, which is additive and retained.

| Check | Result |
|---|---|
| Unit | `active (running)` since 2026-12-23 23:27:17 JST; one `omp acp` child (`omp-card-e941a402…`, `--approval-mode=yolo`) and one `omp` worker daemon |
| `GET /` | 200, the 781-byte app shell |
| `GET /settings.js` vs the worktree file | byte-identical (md5 `0fcb627d2df21b5f7e0e433552e09e58`) — the process serves the `71993da` tree |
| `GET /app.js`, `/styles.css`, `/original/styles.css` | 200 |
| Monaco `GET /vendor/monaco/vs/loader.js`, `/editor/editor.main.js`, `/editor/editor.main.css` | 200 — 30051 / 3422447 / 111736 bytes with JavaScript/CSS content types; Monaco 0.44.0 is installed at `node_modules/monaco-editor/min/vs` and served by `personal/host.py:33` |
| `GET /api/storage` | `roots.mycelium=/mnt/data/mycelium/ninereeds`; Ninereeds `layout=manifest` at `ninereeds/store.sqlite3`, `manifest=true`, `archiveState=verified`, `retiredSourceState=verified`, `volume.ok=true`, one mind, `incompleteSetup=[]` |
| `GET /api/storage/summary` | `version=1`, `volumeAvailable=true`, one mind, `automaticScheduling=false`, `pruning=false` |
| `GET /api/storage/operation` | `null` — no storage operation pending or active |
| Recall — `GET /api/mycelia/2369150e…/memories?q=…` | 200, memories returned |
| Capture — `POST /api/mycelia/2369150e…/memories` | 201, entry `c55f3b02ec624bf8b1b719bc84b7848d`, read back by `GET …/memories/<id>` with `source=control-room` (probe retained) |
| `GET /api/ide-runtimes` | 200; `codex`, `oh-my-pi` and the configured runtimes all `available=true` |
| Journal since the restart | 372 request lines — 369×`200`, 2×`201`, 1×`404` (23:27:25, the routine browser startup miss); no traceback, error or 5xx |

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
   from its own checkout `/home/aomukai/mercury` (the gateway unit's
   `WorkingDirectory` and `PYTHONPATH`), data root
   `/home/aomukai/.local/share/mercury/mycelium`, own units
   (`mercury-gateway`, `mercury-mycelium`, `mercury-tool-proxy`). Qualified as a
   Control Room consumer in Phase 9B. Port-vs-rewrite decision still open.
2. **Mycelium separation** — implemented, tested and **live**: `control-room.service`
   runs `d56e6d8` and resolves Ninereeds through `/mnt/data/mycelium/ninereeds` (see
   *Production*); Vesta (Mercury) is migrated to `/mnt/data/mycelium/vesta`. Both mind
   stores now live outside their data roots. Relocation and adoption are automated by
   `personal/storage_migration.py`, `personal/storage_recovery.py`,
   `personal/storage_operations.py`, `personal/storage_adopt.py` and the detached
   `personal/storage_cutover.py` orchestrator; their Settings interface is
   implemented, tested and published (`9d69378c0b`) and served live from the
   worktree (see *Settings storage UI* under *Verification of the deployed patch*).
3. **`workshop/`** — not established. `/home/aomukai/workshop` exists and is empty.

## Per-mind workshop directories (2026-12-24)

Distinct from the operator's `workshop/` (singular) in TODO.md: this is
`workshops/` (plural), inside the installation. Each mind gets its own
housekeeping directory under the running installation root, `<install
root>/workshops/<mind-slug>/`, with a `HOUSEHOLD.md` log. It is ordinary storage
for artefacts that must not be committed — scratch scripts, test data, temporary
databases and backups, logs and build output — not a sandbox: it grants and
withholds nothing, and the mind's execution is unrestricted either way. The log
assists manual housekeeping and is neither watched nor enforced.

- **Owner.** `personal/workshops.py` (`INSTALL_ROOT` = the checkout the host serves
  from, `DIRECTORY = "workshops"`, `LOG = "HOUSEHOLD.md"`; `slug`, `path_for`,
  `ensure`, `instruction`). Every path is the checkout root, never a memory data
  root. A name with no Latin characters hashes to `mind-<16 hex>` so two minds never
  share a directory.
- **Bootstrap.** `core_presets.identity_anchor(identity, workshop=None)` appends
  `workshops.instruction(path)`; `native_runtime.Runtime` passes
  `_workshop(identity)` at launch, which creates the directory on demand and returns
  `None` on `OSError`, so an unwritable install root costs the note and never the
  turn.
- **Read by consumers.** `GET /api/workshop` answers
  `{version, workshop, mind{id,name}, instruction}` for the active mind, or the same
  keys `null` when no mind is bound. GET only; any other method raises `KeyError` and
  is served as 404 like every unknown route.
- **Mercury** reads that route with its own `mercury/workshop.py` (300 s cache; every
  failure — 404, unreachable, unreadable body, malformed payload — is a silent
  absence) and appends the note to the turn's system prompt beside `MERCURY_PROMPT`
  in `mercury/proxy.py::_chat_turn`.
- `workshops/` is git-ignored.

This checkout serves both minds: the 8765 host's active mind (Ninereeds) and
Mercury's personal host on 8877 (Vesta, data root `~/.local/share/mercury/mycelium`)
both run this `host.py`, so their workshops are siblings under
`/home/aomukai/Control-Room-stable/workshops/`.

**No sandbox `TMPDIR` change.** The sandbox sets `TMPDIR` inside itself
(`personal/agent_sandbox.py`), so pointing it at the install root would break
sandboxed turns; native Codex keeps `profile/ide-tmp`. `TMPDIR` is therefore
unchanged, and the workshop is offered through the bootstrap note only.

**Verified (2026-12-24), from this checkout:**
- `PYTHONPATH=personal python3 -B -m unittest discover -s personal/tests -p test_workshops.py` → 11 tests, OK.
- `… -p test_core_presets.py` → 25 tests, OK (covers the `identity_anchor` callers).
- `… -p test_workspaces.py` → 8 tests, OK (project access unchanged).
- `git check-ignore -v workshops/` → `.gitignore:92:workshops/`; `git status --short --ignored` lists no `workshops/` entry.
- The route is read-only against storage: it calls `memories.Library.personal_ai()` (a
  catalog read) and `workshops.ensure()`, which writes only under the install root.

Committed as `5c117c7`. Serving the route takes only a host restart: whichever of
`control-room.service` (8765) and `mercury-mycelium.service` (8877) has re-imported the
modules answers it. The 2026-12-24 deployment restarted `mercury-mycelium` and
`mercury-tool-proxy` first and verified Vesta's route and note live, then restarted
`control-room.service` from the detached user unit `workshop-deploy-verify`, whose
verdict is `/tmp/workshop-deploy/report.txt` with the raw JSON beside it. A turn does
not break for a missing note.

### Operator acceptance and verified deployment (2026-12-24)

Accepted by the operator for both minds: Ninereeds and Vesta each correctly
identified their own workshop location, its purpose and the `HOUSEHOLD.md`
convention after deployment. The detached verification was re-read and confirmed:
`/tmp/workshop-deploy/report.txt` verdict **PASS (17/17)** — both hosts answer
`GET /api/workshop` with their own mind's directory and instruction, both
bootstrap notes carry the path, both Mycelium roots are unchanged, and both mind
stores are present and untouched across the restarts. The accepted tip is then
published on `origin/stable` and `origin/main`, alongside Mercury's workshop note
on its `main`.

## Open risks

- `recovery9*` and `rehearsal/storage` remain local only; the 16 GB rehearsal tree
  and that history exist only on this disk. `main` and `stable` are published.
- The old development worktree persists on disk, renamed
  `/home/aomukai/Control-Room-OLD-DONT-SCOUR-FOR-CODE`; Mercury runs from
  `/home/aomukai/mercury` instead (see *Goal state*), so nothing served reads the stale
  files there.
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
- `/api/workshop` is served only by a host that has re-imported the modules: an
  un-restarted 8765 or 8877 answers 404 there and Mercury's note is absent until it is
  restarted (see *Per-mind workshop directories*).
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

## Stale-turn reconciliation fix deployed to both hosts (2026-12-25)
- Fix commit 0f63cc6717 on stable ("fix(acp): end the turn when the runtime reports no live turn
  (promptRequired)"): personal/acp_runtime.py and tests/test_rollover.py. Oh My Pi answers
  _session/steering with promptRequired when joinActiveTurn finds nothing to join, so the
  session/prompt response the loop waits on never arrives and the turn stayed running until an
  operator steer or ripcord arrived; the fix records turn.reconciled reason=promptRequired and
  ends the turn. Unit tests: tests.test_rollover.UnansweredPromptTest is red on the base
  (both tests fail with status failed != completed) and green on the fix.
- Deploy revision: personal/acp_runtime.py mtime 2026-12-25T23:36:03.215451+09:00
  (sha256 171cc3c3b6c2dc21209710649b9706bf9dfd820b8cba43f50dfd92ae07905676). Both units exec
  that module, so both must be restarted to load it.
- Vesta (mercury-mycelium.service, port 8877): restart 1761685 -> 2296620,
  started Fri 2026-12-25 23:44:16 JST. Verdict PASS. Store size 518381568 inode null mtime 2026-12-25T22:55:39.861106+09:00.
- Ninereeds (control-room.service, port 8765): restart 1769182 -> 2297933,
  started Fri 2026-12-25 23:47:48 JST. Verdict PASS. Store size 546508800 inode 51642381 mtime 2026-12-25T23:46:59.578044+09:00.
  The restart also ended the omp session that armed it (the session lives in the
  control-room.service cgroup) and two stray test-environment gateways from conversation
  bfcce476 (pids 2206716, 2208751); DISCORD_BOT_TOKEN is held by mercury-next.service,
  which is outside that cgroup and unaffected.
- Checks: MainPID changed on both hosts and each process start time is after the module mtime;
  authenticated GET /api/workshop names Ninereeds/2369150e28ed41c6b5573cfcf77e6896 at /home/aomukai/Control-Room/workshops/ninereeds on 8765 and Vesta/59733dfb61c64179a76447754278e401 at /home/aomukai/Control-Room/workshops/vesta on 8877;
  /api/personal-ai resolves each mind;
  the mind stores were not recreated (Vesta: size and mtime unchanged; Ninereeds: dev+inode
  unchanged); ExecStart still names --mycelium-root /mnt/data/mycelium/ninereeds and
  /mnt/data/mycelium/vesta; tracebacks since the Ninereeds restart: 0.
  /api/storage/summary answers only on the authoritative host (8765), as before.
- Residual exposure: the fix is proven by unit test plus start-time-vs-mtime loading evidence;
  a live promptRequired has not been observed on either host yet. No silent-turn watchdog was
  added on purpose (a quiet runtime with no steering traffic is indistinguishable from a long
  legitimate tool run), so a lost prompt response with no steering traffic still stalls until a
  steer or ripcord arrives.
- Evidence: workshops/ninereeds/stale-turn-deploy/evidence/ (pre/post JSON, report.txt,
  verdict.txt, ninereeds-deploy.log). Local stable and origin/stable have diverged
  (origin/stable 781bbd0 is not a descendant of 73f3cda); nothing was pushed.

## Temporary agent-stderr diagnostics deployed (2026-12-26)
- Commit a4206a2764 on stable ("feat(diag): capture each launched agent's stderr per turn
  (temporary)"): new personal/agent_stderr.py plus the _AppServer stderr_path wiring in
  personal/native_runtime.py and personal/acp_runtime.py; TODO.md item 7 tracks removal.
  Every launched agent's stderr is drained with raw writes into
  <data_root>/agent-logs/<runtime>/<conversation>/<time_ns>.<pid>.log, outside conversation
  profiles so cleanup.clean_profile cannot delete it. Retention: files older than 24 h are
  pruned by mtime at each capture; per-file cap 2 MiB after which the drain keeps reading but
  stops appending. Chosen to investigate the Dec-26 mid-turn termination ("The runtime
  connection closed." with stderr previously sent to DEVNULL).
- Micro-tests (workshops/ninereeds/agent-stderr-deploy/microtest.py): real Popen+drain
  capture, unchanged default, cap and aged pruning -- all pass. Committed locally on stable;
  not pushed (the branch carries unrelated unpushed commits).
- Deploy: control-room.service PID 2297933 -> 2443613, started Sat 2026-12-26 16:18:45 JST;
  start newer than every edited module mtime: yes.
  Readiness on port 8765: yes. Tracebacks since the restart: 0.
- End-to-end: live capture files observed after the resumed turn's own launch:
  1 file(s).
  - agent-logs/omp-card-e23cc6d39463e77ee27a5ee3/560c6a74fabf45c196afe41aa2dc902c/1798269875074193358.2443613.log (0 bytes):

- Verdict: PASS. Evidence: workshops/ninereeds/agent-stderr-deploy/evidence/
  (deploy.log, verdict.txt, captures.txt, journal.txt, module-mtimes.txt).

## Temporary agent-stderr diagnostics: exit-status recording (2026-12-26, rev 2)
- Commit 30949a7488 on stable ("feat(diag): record each launched agent's exit status beside
  its stderr trace"): follow-up to a4206a2. When an agent process dies, its turn log gains
  "[control-room] agent ended: signal SIGTERM (-15)" or "... exit code N": a graceful
  self-exit (0), an outside signal and an error exit stay distinguishable even when the agent
  ends silently -- which stderr alone cannot show (the Dec-26 shape). Retention unchanged:
  24 h age pruning by mtime at each capture; 2 MiB per-file cap.
- Micro-tests extended (microtest.py): a real Popen killed with SIGTERM records
  "signal SIGTERM (-15)"; exit code 3 records "exit code 3" -- ALL PASS (5 tests).
  Committed locally on stable; not pushed (the branch carries unrelated unpushed commits).
- Deploy: control-room.service PID 2443613 -> 2449114, started Sat 2026-12-26 16:35:35 JST;
  start newer than every edited module mtime: yes.
  Readiness on port 8765: yes. Tracebacks since the restart: 0.
- End-to-end: live capture files observed after the resumed turn's own launch:
  2 file(s).
  - agent-logs/omp-card-e23cc6d39463e77ee27a5ee3/560c6a74fabf45c196afe41aa2dc902c/1798269875074193358.2443613.log (0 bytes):

  - agent-logs/omp-card-e23cc6d39463e77ee27a5ee3/560c6a74fabf45c196afe41aa2dc902c/1798270195422270570.2443613.log (0 bytes):

- Verdict: PASS. Evidence: workshops/ninereeds/agent-stderr-deploy/evidence/
  (deploy.log, verdict.txt, captures.txt, journal.txt, module-mtimes.txt).

## Harness freedom (stages 2a/2b/2d) deployed on main (2026-12-27)
- Commit 6928116 on main, "feat(core): a card names its harness, and Codex runs a card's own
  endpoint": personal/core_presets.py gains the first-class `harness` column and its in-place
  migration (`_harness_schema`), personal/acp_runtime.py gains `card_harness()` / `codex_card()`
  and `AgentRuntimes.codex_card_runtime()`, personal/native_runtime.py binds a card's own
  endpoint/model/effort/key on the Codex command line (`model_providers.control_room_local`,
  `env_key="CONTROL_ROOM_CODEX_LOCAL_KEY"`), and personal/tests/test_workspace_card_routes.py
  gains the two route tests. The local `stable` commit 996f9d2 carries the identical tree
  (`git diff 996f9d2 6928116` empty), so nothing needs pushing.
- Merged into main by PR #62 (fast-forward series), merge commit 625f85e; 6928116 is an
  ancestor of HEAD and of origin/main.
- Deploy: control-room.service PID 2478522 -> 2933889, started Sun 2026-12-27 02:16:05 JST;
  start newer than every edited module mtime (02:08:40): yes. Readiness on 8765: yes --
  GET /api/version answers {"capabilities":{"capabilityVersion":1,"effort":{"policy":1}}}.
- Stage 2d proof, real Codex-harness card execution through Control Room + Mycelium on main
  6928116 (isolated host :8795, data root outside the repo, failure-free): PASS, 21/21 checks.
  A card saved with cli="codex" resolves harness=codex/providers as openai-compatible; the
  started conversation turn launched a real, bwrap-confined `codex app-server` child (argv[0]
  /usr/bin/bwrap) carrying `-c model_provider="control_room_local"` with the card's
  base_url "http://127.0.0.1:18081/v1", wire_api="responses", requires_openai_auth=false,
  model=qwen4-35b-a3b-custom-qwen4-35b-a3b-abliterated and model_reasoning_effort="high";
  the endpoint key is in the child's ENVIRONMENT (CONTROL_ROOM_CODEX_LOCAL_KEY), named but not
  valued in argv; the turn's turn_provenance row names the card (presetId + core "Codex Strata
  2d") and its runtime codex-card-8bc6b9af275a1552725adafe.
- Mercury consistency: GET :8877/api/core-registry ->
  {"protocol":"core-registry/v1","registries":[{"id":"main"}]}.
- Live card store: GET :8765/api/core-presets -> 10 cards, every one carrying `harness`
  (9 Oh My Pi-family, 1 Codex).
- Evidence: workshops/ninereeds/verify-2026-12-27/{stage2d_proof.py, stage2d-result.json}
  (the isolated host data root /home/aomukai/ninereeds-iso2d was removed after the run).
- Verdict: PASS.

## Stage 1 recovery: a pending continuation outlives a host restart (2026-12-27)
- PR #63, "feat(recovery): continue the checkpoint a restart outlived (Stage 1)", head 9925d50,
  merged into `main` as merge commit 6ad2e5c; local `main` == `origin/main` == 6ad2e5c, tree
  clean. The change: a conversation-profile turn on a custom ACP runtime whose ripcord handover
  is accepted with `continuation="resume"` and no blockers writes a durable
  `continuation='pending'` row plus a checkpoint snapshot, and the host keeps the successor
  himself; `AgentRuntimes.adopt_pending()` re-arms that row at host startup, so a pending
  continuation outlives the process that created it.
- Stage 1 proof on an isolated host (:8796, data root `/home/aomukai/ninereeds-iso1` outside the
  repo, venv python, custom runtime `stage1-fake`): PASS, 19/19 checks. The harness watched the
  predecessor row and, the instant it read `continuation='pending'` with a snapshot, SIGSTOPped
  the host and asserted the conversation still held exactly one turn (it won that freeze
  window); then SIGKILL + restart on the same root and port. The restarted host started exactly
  one successor (9b3a37ac) whose `predecessor` is the frozen turn (88e72eba), whose question is
  exactly "Resume from your verified checkpoint.", and whose prompt carried the checkpoint
  payload (objective/verified/outstanding/next_action markers) with no operator marker; the
  predecessor's lifecycle was exactly ["checkpoint.accepted","continuation.started"] with no
  continuation.failed and no pending_decisions row; `GET /api/version` answered after the
  restart.
- The effective production `ExecStart` is the drop-in `control-room.service.d/override.conf` →
  `/usr/bin/env -C /home/aomukai/Control-Room /home/aomukai/Control-Room/run.sh …`, so
  restarting the unit deploys the current checkout; the table rows near the top of this file
  that name `/home/aomukai/Control-Room-stable` are stale (that path no longer exists).
- Evidence: workshops/ninereeds/stage1-proof/{stage1_proof.py, fake_acp_agent.py,
  stage1-result.json, SPEC.md, evidence/run.log}; isolated data root
  `/home/aomukai/ninereeds-iso1` kept for inspection (outside the repo).
- Verdict: PASS.

## Rollover depth no longer bounds durability (2026-12-27)
- Found live while the host was still pre-merge: `rollover_enabled` carried `depth < 8`, so the
  ninth automatic continuation of a chain ran with rollover **off** — `python …/ripcord.py`
  answered `Ripcord is unavailable for this turn.`, no checkpoint could be sealed, and no
  successor could ever start. A long chain silently became a session that a restart could only
  destroy: the loss this operation exists to remove (a mind that rolls over mid-tool-call and
  spends half its context redoing finished work).
- PR #64, "fix(recovery): durability is never bounded by the rollover depth", head 1632258,
  merged into `main` as merge commit 739ddfb; local `main` == `origin/main` == 739ddfb, tree
  clean. The depth bound left `rollover_enabled` — a turn at any depth can seal its checkpoint —
  and now lives in `_continuation_block` as `MAX_CONTINUATION_DEPTH = 32`: a turn past the bound
  still seals, records `continuation.skipped` with that reason, and stays resumable by hand
  (`rollover_ready(resume=True)` never consults the bound); only the automatic successor stops.
  An operator reply still resets the depth, so working under one message keeps rolling over.
- Red-first, then green: `tests/test_rollover.py::HostContinuationTest`
  {`test_a_turn_at_the_depth_limit_still_seals_its_checkpoint`,
  `test_below_the_depth_limit_the_successor_is_armed`} — both fail on the old expression, pass
  now. Scoped suites: `tests.test_rollover tests.test_ripcord`
  `personal.tests.{test_continuation_chain,test_ide_continuation,test_native_continuation,
  test_execution_recovery,test_native_conversation_profile,test_pending_decisions,
  test_lifecycle_events,test_ripcord_transport,test_timeout_recovery}` — 145 tests, 4 skipped,
  OK. PR CI: ubuntu PASS (both runs); the windows jobs fail with the same pre-existing
  environment artifacts PR #63 had.
- Verdict: PASS.

## Stage 1 deploy: control-room.service restarted onto f9afc6e (2026-12-27)
- f9afc6e is live: the production unit (`~/.config/systemd/user/control-room.service`, ExecStart
  `/usr/bin/env -C /home/aomukai/Control-Room run.sh --port 8765 --data-root
  /home/aomukai/.local/share/control-room/personal --mycelium-source /home/aomukai/Mycelium
  --workspace /home/aomukai/Control-Room --omp-model trainbox-qwen/qwen4-35b-a3b --service`) was
  restarted by the detached unit `ninereeds-stage1-deploy` — a restart SIGKILLs the agent session
  in the service cgroup, which is why the deploy records its own evidence. MainPID 2933889 →
  2956264 at 03:15:17 JST, later than the newest edited module (STATUS.md, 03:15:06); HEAD
  f9afc6e == origin/main, worktree clean.
- The first pass left its verdict at FAIL for two checker bugs, not deployment bugs: it probed
  `/api/version` unpaired (401 — the app answers only a paired browser) and counted the old
  process's expected shutdown traceback (`RuntimeError: The runtime connection closed.` — the
  restart killing its own agent) as a deploy failure. `stage1-deploy/deploy.sh` now pairs through
  `host.py --print-launch-url` with the service's own `--data-root`/`--port`, and counts
  tracebacks under the new MainPID only.
- Re-verified on the running host with `STAGE1_DEPLOY_VERIFY_ONLY=1` (no second restart): PASS —
  `GET /` → 200; paired `GET /api/version` → 200
  `{"capabilities": {"capabilityVersion": 1, "effort": {"policy": 1}}}`; 0 tracebacks under the
  new pid; HEAD f9afc6e == origin/main; worktree clean. The merged code is the code the running
  host serves.
- Evidence: workshops/ninereeds/stage1-deploy/evidence/{deploy.log, verdict.txt, journal.txt,
  version.json, cookies.txt, status-section.md} for the verify-only pass, and
  evidence/attempt-1/ for the restarting pass.
- Verdict: PASS.

## Astra prompt cache: plan-bridge identity fix written and tested, effect test blocked (2026-12-27)
- The Codex Plan bridge (`personal/plan_proxy.py`) discarded the client's conversation
  identity and re-issued every upstream request as an anonymous `Control Room` client. It now
  allow-lists and forwards `session-id`, `thread-id`, `x-client-request-id`, `x-codex-window-id`,
  `x-codex-turn-metadata`, `x-codex-beta-features` and `originator`, each accepted only as one
  bounded printable value and otherwise refused with 400 before any upstream request; the plan
  token still replaces `Authorization`, and the anonymous `User-Agent`/`originator` defaults
  remain the fallback. Branch `fix/plan-bridge-conversation-identity` off `3747420` (== `origin/main`).
  `personal/tests/test_plan_proxy_affinity.py` 4 passed; `test_reasoning_effort.py` +
  `test_chatgpt_plan_web.py` 14 passed, 1 skipped.
- The effect is **not** measured. The ChatGPT plan window answers
  `subscription_sharing_usage_limit_exceeded` (zero-token, ~1 s) on every attempt since
  2026-12-26T19:01:42Z, and a one-request turn earlier in the same session did succeed, so the
  window opens and closes within minutes and cannot be predicted. Nothing is merged and nothing is
  deployed; the live host still serves the pre-fix module, because a module loads once per process
  (`host.py:1590` imports `native_runtime` lazily, and `native_runtime` imports `plan_proxy` at its
  top level), and MainPID 2956264 started 03:15:17 — before this fix was written.
- Measurement is armed and cheap: detached `workshops/ninereeds/astra-cache-probe/run_window.sh`
  polls every 60 s with `replay_cache_probe.py matrix` — the exact body a real Codex client sent,
  replayed three times per header arm at `api.openai.com/v1/responses` — and then runs the codex
  A/B `live_affinity_ab.py`, so the two probes cannot race for one window. Results land in that
  directory (`window_result.txt`, `live_ab_result.txt`).
- New evidence *against* the header hypothesis, recorded in
  `workshops/ninereeds/astra-cache-findings.md` §6-8: codex already sent `prompt_cache_key` (the
  session uuid) in the request body, which the bridge forwarded verbatim, and both A/B arms
  reported the same single request (`input=11475 cached=7424`). Two more clients' headers stay
  dropped and untested (`x-codex-exclude`, `x-codex-exclude-stream-fields`,
  `x-openai-internal-codex-responses-lite`). Independently measured for the record: the other
  plan-route client, `chatgpt_plan.py` (the OMP card, which sends no codex header and no
  `prompt_cache_key`), reports 6.95% cached over 371 requests in 13 `control-plan/gpt-6.3-astra`
  sessions (521,216 cached of 7,501,660 input; only 33 requests cached at all) — the endpoint
  does serve cached tokens, it just never finds a matching conversation prefix.
- Until the measurement lands: run Astra on card `f903c81955284319a212ec2de4944dbb` (**Astra Low ·
  Codex Native (defaults)**), the only route with a verified extending cache (~99%); treat
  `da4adfb0` (Codex Plan) as the expensive route. The plan token's audience is
  `https://api.openai.com/v1`, so the bridge cannot simply borrow codex's own
  `chatgpt.com/backend-api` transport. Loading any bridge change into production needs a
  `control-room.service` restart, which SIGKILLs live agent sessions — an operator decision.
- Verdict: PENDING — fix written and unit-tested; nothing merged or deployed.

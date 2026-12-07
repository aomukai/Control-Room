# Cartography — Control Room / Ninereeds (self-map, T0)

> **Scout:** Hermes (model `deepseek/deepseek-v4.1-flash` via OpenRouter) — *same core* as the
> resident, different seat (external, Discord-side).
> **Territory:** `github.com/aomukai/Control-Room` @ `3f202a1` (main).
> **Scale:** ~14.9k LOC — 8,038 Python (`personal/*.py`) + 6,849 JS (`personal/public/*.js`).
> **Method:** structural read (layout, boot/API, runtimes, memory pipeline, docs). Read-only.

---

## 1. Territory map

| Region | Files (LOC) | What it is |
| --- | --- | --- |
| **App host / API** | `host.py` (707) | Loopback HTTP on **:8765**; every `/api/*` gated by the pairing cookie; serves `personal/public/`. |
| **Agent runtimes** | `native_runtime.py` (1075), `acp_runtime.py` (750), `omp_sdk.py`, `omp_workbench.mjs` | Two parallel launch paths: **Codex** (native) and **ACP/OMP**. |
| **Cores & providers** | `core_presets.py`, `omp_catalog.py`, `openai_provider.py`, `chatgpt_auth.py` (612), `chatgpt_plan.py` (336), `plan_proxy.py` (299), `assistant_provider.py`, `runtime_discovery.py` | Core cards, OpenRouter/DeepSeek providers, ChatGPT OAuth plan path. |
| **Memory** | `memories.py` (569), `memory_models.py` (549), `memory_processing.py` (439), `memory_access.py`, `recall_stdio.py`, `recall_tools.py`, `omp_memory.py` | The store + the curator pipeline + recall tooling. |
| **Conversations** | `conversations.py` (572) | Turn/session model, the sqlite tables. |
| **Sandbox** | `agent_sandbox.py` (203), `sandbox_mounts.json` | Bubblewrap (`--unshare-all --share-net`); extra mounts host-side. |
| **Auth / grants** | `workspaces.py` (289), `pairing.py` (132), `yolo.py` (57), `widget_layout.py` | Workspace grants, pairing, auto-approve, layouts. |
| **Frontend** | `public/`: `widgets.js` (1813), `native.js` (957), `app.js` (841), `presets.js` (828), `conversations.js` (547), `workspace.js` (493), `markdown.js`, `memory-settings.js`, … + `original/` (chrome) | The Workbench UI; widget registry; mode/pane system. |
| **Docs** | `docs/architecture/` (IDENTITY-AND-CORES 376, CONTINUITY 25), `docs/study/` (ASSESSMENT 117, CONTROL-ROOM 69, CODEX 48, EVIDENCE 63) | Intent + decision + study. |
| **Packaging** | `service.py` (227), `run.*`, `setup.*`, `tools/package.py` | Launcher, source bundle (Linux tar + Windows zip). |

---

## 2. Rabbit holes

Tags — **[DIVERGE]** docs/impl disagree · **[HYPOTHESIS]** claimed, not demonstrated ·
**[ABSENT]** blind spot (no coverage) · **[THIN]** covered shallowly.

### A. The identity brief vs. the shipped decision — [DIVERGE] *(the one to chase)*
`IDENTITY-AND-CORES.md` (376 lines) is the **research proposal**: multiple stores, identity
reassignment, personality *emerging* from experience (not prescribed), bootstrap = *"You are
Ninereeds. Recall the rest yourself."* `CONTINUITY.md` **supersedes** it: **one** store, one
named mind, core cards = *execution settings*, system instruction = *"You are {name}. Figure
the rest out on your own."* IDENTITY carries a "Historical record" banner but is still the
longest doc in the repo. → **Which of the 8 §2 bootstrap-recall items (prior interactions,
relationships, commitments, decisions+rationale, failed approaches, acquired procedures,
comms prefs, self-limits) literally exist today, and which are aspiration?** No ledger answers this.

### B. Cross-core continuity is announced as a hypothesis — [HYPOTHESIS]
CONTINUITY §"Research in the Lab" states plainly that recognizing the same relationship across
models is *unproven*, and sketches the experiment (hold a decision + correction + task, vary the
core/init, count turns and lookups to recover). Nothing in-repo shows it run. → **This is the
project's central open claim and its highest-value experiment.**

### C. Naming discipline vs. the public repo — [DIVERGE]
Product rule: *"mycelium"/"mycelia" must never surface user-facing* (vocabulary = **memories /
mind / cores**). Yet the public repo's own architecture doc is titled "**Mycelium OS**", `docs/`
uses it openly, and internal identifiers survive (`/api/mycelia/<id>/…`, `mycelium-change`). → Is
published-internal naming acceptable, or a leak? Undecided in-tree.

### D. Two agent paths, no parity spec — [DIVERGE → drift]
Codex (`native_runtime`) and ACP/OMP (`acp_runtime`) diverge in tool approvals (the Workbench
path has a *silent denial* wart), tool-call dialects (DeepSeek DSML / U+200B leak + healer pin),
and launch env. No doc states the intended parity. → **Where must the two paths agree, and where
may they differ?** Parity is a recurring theme, not a one-off bug.

### E. The frontend has no spec — [ABSENT]
`widgets.js` (1813) is the largest file in the repo. AGENTS.md says "use the existing widget
registry and lifecycle" — but no doc defines it. The mode system, the **queue-not-lock** composer,
the reusable `<dialog>` pattern, pane-resize — all live in operator skill, not repo docs. →
**The frontend is the least self-describing region** despite being half the code.

### F. API surface is implicit — [ABSENT]
The `/api/*` contract exists only as code in `host.py`; no schema/OpenAPI. → A new core, runtime,
or client must reverse-engineer it.

### G. The curator lifecycle is under-documented in-tree — [THIN]
queued → review → stored / blocked / failed / discarded, with batching (`MAX_CLAIMS` 64,
`MAX_TOTAL_CLAIMS` 512) and guarded migrations — described in prose elsewhere, not diagrammed in
the repo. → The pipeline is the heart; the repo doesn't carry its model.

### H. ChatGPT path known limits — [THIN]
"Instant" mode unreachable via the plan API; the SSE-omits-`Content-Type` trap; live chatgpt.com
sync deliberately not built. Real, but thin in-repo (lives in operator knowledge).

### I. Self-referential — the repo specs its own self-understanding — [HYPOTHESIS]
The docs describe *this exact exercise*: cognitive awakening, reconstruction through recall,
measurable orientation (turns / tokens / lookups to continuity). The repo is a spec for the
machine reading it. → The risk is that the **spec is elaborate and the demonstration is pending.**

---

## 3. Meta

The repo is unusually self-aware — it states its own open questions (A / B / I) honestly rather
than papering over them. The most valuable rabbit hole isn't a missing feature; it's the
**aspiration/result gap**: a rich *proposal* layer (IDENTITY-AND-CORES) and a concrete *shipped*
layer (CONTINUITY) that share no "what's demonstrated vs. still only hoped" ledger.

**That ledger is the thing this baseline should produce.** Everything else (frontend spec, API
schema, curator diagram, parity rules) is documentation debt — real, but downstream of getting the
one honest scoreboard: claim → status → evidence.

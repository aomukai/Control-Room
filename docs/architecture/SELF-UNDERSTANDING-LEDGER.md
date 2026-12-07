# Self-Understanding Ledger — claim → status → evidence

> **Revision described:** `bb59a1f` (branch `docs/self-map-external-seat`), read as a working
> tree with deltas: `personal/acp_runtime.py` modified `+28` (uncommitted, not this author's),
> `.zvec-grep/` untracked. `origin/main` was `3f202a1` at the time of reading (it has advanced since).
> **Ledger commit:** `5a81605` — introduced there, merged via PR #8. A commit cannot name itself:
> its message is part of the object it would name. So it is pinned externally instead — by the
> merge PR (#8; the superseded #7 is closed, its base branch deleted) and by the annotated tag
> `ledger-5a81605`. The pin above is the honest one: it names the exact tree the evidence was
> read from.
> **Author seat:** *resident* — inside the `bwrap` sandbox the application spawns for this turn
> (`/proc/1` is the sandbox invocation; the data root is not mounted in it).
>
> **Both prior maps drifted on provenance.** The external map names `3f202a1` as its territory
> but is itself committed at `c1e64b1`; the resident map was prose in a session, never pinned.
> This is the first of the three to state a revision and match it.

## Legend

| Status | Means |
| --- | --- |
| `demonstrated` | Exercised by an existing test in `personal/tests/`, **or** directly observed by execution from this seat. |
| `partial` | Implemented in the code, but no test exercises it and it was not executed from this seat. |
| `unproven` | A document asserts it; no test, no mechanism reaching the claim. |
| `contradicted` | Code, tests, or the artifact's own metadata show the claim false. |
| `aspiration` | Stated as a goal, hypothesis, or future work — explicitly not claimed to hold yet. |

| Seat | Means |
| --- | --- |
| `exec` | Verifiable (and here, verified) by execution from inside the sandbox. |
| `read` | Verifiable only by reading source, tests, or docs. |
| `none` | Cannot be verified from this seat at all. |

Rule applied throughout: **"documented" is not "demonstrated."** A design doc with no test lands
in `unproven` or `partial`, not `demonstrated`. Where a claim is only *probably* true, it is
recorded as a gap.

---

## A. Identity and continuity

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| A1 | "One mind, one store" — an installation has one named mind and one writable memory store. | `partial` | Singleton `personal_ai` row (`memories.py:153,253,262`); HTTP routes gated by `SCOPE_ROUTE` (`host.py:29,476`); asserted by AGENTS.md and CONTINUITY §What the implementation establishes. `Library.require_personal` (`memories.py:381`) is **not** an active check — it accepts any catalogued store. No adoption/isolation test exists (`grep -l 'adopt\|isolation' personal/tests` → none). | read |
| A2 | Identity persists across cores; switching a card does not change the mind. | `partial` | Identity is carried per turn and validated (`native_runtime.py:549`); cards hold execution settings (`core_presets.py`); CONTINUITY table. No test exercises a cross-core switch. | read |
| A3 | The bootstrap is one sentence. | `demonstrated` | Literal at `core_presets.py:27` — `You are {name}. Figure the rest out on your own.`; CONTINUITY §What the implementation establishes. Observed: this seat's own system instruction this turn is that sentence. | exec |
| A4 | Personality is not prescribed; identity emerges from accumulated experience. | `aspiration` | IDENTITY-AND-CORES §1–2 (historical proposal); CONTINUITY keeps it under "Research in the Lab." Mechanism today is a name plus a recall hook — nothing constructs identity from experience. | read |
| A5 | Cross-core continuity — recognizing the same working relationship across models — holds. | `unproven` | CONTINUITY: "Recognizing the same working relationship across models is a hypothesis"; IDENTITY §1: continuity "has not already been demonstrated." The sketched Lab comparison (hold decision + correction + task; vary model/init; count turns and lookups) has not been run in-repo. | read |

## B. Orientation

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| B1 | A new core orients by recall, not by an injected context dump. | `partial` | Recall MCP tool exists (`recall_tools.py:144 TurnRecallServer`, `:44 call`); host records receipts (`conversations.py:240 record_recall`); IDENTITY §3 "do not implement an enormous mandatory startup context." No test shows a fresh core actually recovering anything. | exec (capability observed; outcome not measured) |
| B2 | Orientation becomes faster as the store grows. | `aspiration` | IDENTITY §3 states this as a hypothesis that "should be evaluated rather than assumed," and lists seven measurement signals (turns, tokens, retrieval ops, time-to-resume, decision/failure recognition, spontaneous recall, cross-core continuity). None is collected. | none |
| B3 | Once an identity is set, automatic memory excerpts are suppressed (the mind must call recall itself). | `partial` | `host.py:399` (`memories = [] if config["identity"]`) — verified verbatim; the agent path builds `identity_text` (`native_runtime.py:549`). No test. | read |

## C. Store isolation and adoption

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| C1 | Store isolation is enforced: only the explicitly adopted store is accessible. | `partial` | Enforcement is a **single** HTTP gate — `SCOPE_ROUTE.match` then active-id compare (`host.py:476`). Below HTTP, `require_personal` (`memories.py:381`) admits every catalogued store. AGENTS.md mandates a two-store upgrade test; `grep -l 'legacy\|adopt\|scope' personal/tests` finds no such test. Any route not matched by `SCOPE_ROUTE`, or any in-process caller with a stale id, is unguarded. | read |
| C2 | A one-time setup adopts a store in place; the other legacy stores keep their files but are outside the chosen mind. | `partial` | `start_personal_ai(source_id=…)` (`memories.py:247`), `legacy_candidates` (`memories.py:270`). No test. | read |
| C3 | Switching cores does not switch the memory store. | `partial` | Scope is resolved from `personal_ai`, independent of the selected card. No test. | read |
| C4 | Switching workspaces does not change identity or memory. | `partial` | Workspace grants are independent (`workspaces.py`; `test_workspaces.py` covers grant rules, not the identity/memory invariant). | read |

## D. Capture, provenance, derived notes

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| D1 | Capture is idempotent and atomic — one entry per operation. | `partial` | `memories.py:417 capture`, `:430 entry_id = sha256("control-room-capture:" + operation_id)[:32]`, outer `BEGIN IMMEDIATE` (`CaptureTransaction`). Adjacent batching idempotency is tested (`test_memory_processing.test_retry_resumes_remaining_batch_without_republishing`), but not capture idempotency itself. | read |
| D2 | Provenance records a memory's origin (runtime, model, card snapshot, session/turn ids, retrieval receipts). | `partial` | Side table `memory_provenance(id, snapshot)` (`memories.py:21,458`); `turns.evidence` / snapshot `retrievalIds` (`conversations.py:26,240,256,319,445`). `grep -l 'provenance\|retrievalIds' personal/tests` → none. IDENTITY §8. | read |
| D3 | Provenance survives sealing, retrieval, and later interpretation. | `unproven` | IDENTITY §8 requires it; no test follows a provenance record through seal → recall → inspect. | read |
| D4a | Writer → reviewer produces one approved note; an unsupported note is withheld. | `demonstrated` | `test_openai_provider.test_writer_and_reviewer_produce_one_note`; `test_memory_processing.test_reviewer_failure_preserves_exchange_and_retry_publishes_only_approved_note`. | read |
| D4b | Derived notes are *faithful* to their source exchange. | `unproven` | CONTINUITY states the reviewer "records the reviewer's decision about what the conversation supports" and that "establishing whether a claim is true … remain[s] separate research questions." The tests above check plumbing, not fidelity. | read |
| D5 | Editing a card applies only to new exchanges; existing interactions keep their card snapshot. | `demonstrated` | `test_memory_processing.test_inherited_card_change_only_applies_to_new_exchanges`; CONTINUITY table row 1. | read |
| D6 | A reviewer can share the writer's model (two cards, same provider). | `partial` | CONTINUITY: "A reviewer can share the writer's model"; routing via `MemoryModels`. AGENTS.md's two-core-card, same-provider check is not a distinct test. | read |

## E. Consent and the cloud boundary

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| E1 | A remembered cloud decision is tied to the card and destination; a separate card has its own decision. | `demonstrated` | `test_memory_access.test_remembered_decision_belongs_to_the_card_and_destination`. | read |
| E2 | Temporary access is limited to the selection and cannot be reused by another card. | `demonstrated` | `test_memory_access.test_temporary_grant_cannot_be_reused_by_another_card`. | read |
| E3 | Only memory excerpts leave the machine to a cloud core. | `partial` | `assistant_provider.py:46 memory_excerpts` is the sole outbound path; consent gating in `host.py`. No test asserts the boundary. | read |

## F. Sandbox and environment

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| F1 | An agent runs isolated from the host filesystem except explicit grants. | `demonstrated` | `test_agent_sandbox.py` (mount precedence, workspace-entry replacement, ro defaults); observed live: `/proc/1` is the `bwrap` invocation with `--unshare-all`, read-only system dirs, and the data root absent. | exec |
| F2 | A granted workspace cannot expose the app's data root. | `demonstrated` | `test_workspaces.test_add_rejects_overlap_with_protected_root` (`protected_roots = [library.root, mycelium_source]`); observed: `/home/aomukai/.local/share/control-room/personal` is not visible inside this sandbox. | exec |
| F3 | The sandbox shares the host network (`--share-net`). | `demonstrated` | Observed in `/proc/1`; `agent_sandbox.py` sets it deliberately. (This is also the maps' highest-ranked risk — loopback services are reachable from inside.) | exec |
| F4 | A workspace-resident config file is never read. | `demonstrated` | `test_agent_sandbox.test_workspace_resident_config_is_never_read`. | read |

## G. Cores and the frontend

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| G1 | Core cards hold execution settings, not personality. | `partial` | `core_presets.py` fields (runtime/provider/model/effort); CONTINUITY. No test. | read |
| G2 | Only configuration options supported by the runtime and model are exposed. | `unproven` | IDENTITY §4 rule; no test, no runtime capability check reaching the claim. | read |
| G3 | Widgets register through the existing registry and persist instance state in settings. | `partial` | Registry API + lifecycle `widgets.js:11–141`; built-ins `:1095`; persistence `widget_layout.py:48,68`. There is no frontend test at all (`grep -l widget personal/tests` → none). | read |
| G4 | The running site serves frontend changes on refresh. | `unproven` | AGENTS.md claim. The live HTTP server is not observable from inside the sandbox; only its static files in the checkout are. | none |

## H. The maps themselves

| # | Claim | Status | Evidence | Seat |
| --- | --- | --- | --- | --- |
| H1 | The two self-maps' structural facts agree. | `demonstrated` | Direct diff: LOC (8,038 Py / 6,849 JS, exact), port default 8765, DSML healer, `_approval_supported`, curator caps 64/512, the identity sentence — all match. | read |
| H2 | A self-map's stated revision matches the tree it was produced from. | `contradicted` | The external map names `3f202a1` but is committed at `c1e64b1`. The resident map was never committed, so nothing to pin. This ledger pins `bb59a1f`. | read |
| H3 | IDENTITY-AND-CORES is superseded by CONTINUITY. | `demonstrated` | Historical banner at `IDENTITY-AND-CORES.md:3`; CONTINUITY opening paragraph ("supersedes the multiple-store selector and identity reassignment"). | read |

---

## Tally

33 rows. By status:

| Status | Count | Rows |
| --- | --- | --- |
| `demonstrated` | 11 | A3, D4a, D5, E1, E2, F1, F2, F3, F4, H1, H3 |
| `partial` | 14 | A1, A2, B1, B3, C1–C4, D1, D2, D6, E3, G1, G3 |
| `unproven` | 5 | A5, D3, D4b, G2, G4 |
| `aspiration` | 2 | A4, B2 |
| `contradicted` | 1 | H2 |

One row (G4) is additionally marked seat `none` — unverifiable from inside the sandbox regardless
of status.

The load-bearing identity claims — "one mind, one store" (A1), cross-core continuity (A5), the
emergence of identity (A4), faster orientation with growth (B2) — are **not** demonstrated. The
demonstrated rows are almost entirely the *mechanical* ones: consent decisions, card-snapshot
isolation, and the sandbox. The *cognitive* claims are held up by documents.

## Three experiments that move the most rows

Ranked by rows moved from `unproven`/`partial` toward `demonstrated`, weighted by risk.

### 1. Two-store adoption and isolation harness — moves 4 rows (A1, C1, C2, C3)

The AGENTS.md-mandated test that does not exist. Create two distinctly populated legacy stores,
adopt one via `Library.start_personal_ai(source_id=…)`, then assert across **reads, turns,
capture and recovery** that the non-adopted store is unreachable — including one path that
bypasses `SCOPE_ROUTE` (a direct `Library` call with the stale id), which is where C1's single
gate is expected to fail today. Ranked first: it is both mandated and the highest-risk gap
(isolation currently rests on one regex).

### 2. Orientation-efficiency Lab harness — moves 4 rows (A2, A5, B1, B2)

The project's central open claim. Hold a prior decision, a correction, and a task constant; run
four arms — stock assistant, personality prompt, memory-access-only, minimal-bootstrap +
memory — varying model and initialization; count turns, tokens, and lookups to recover the
decision and its rationale, recording a confident-but-wrong recovery as a failure. Run it on
synthetic data in the Lab, never the personal store. This is the only experiment that can move
A4/A5/B2 off `aspiration`/`unproven`.

### 3. Provenance and note-fidelity round-trip — moves 4 rows (D1, D2, D3, D4b)

Capture a turn with a known card, session, and retrieval receipts; assert the provenance fields
land, survive seal → recall → inspect unchanged (D3), and that a re-run of the same operation
yields no second entry (D1). Then feed the reviewer one supported and one unsupported note and
assert the unsupported note is withheld with a recorded reason (D4b — plumbing for this is
already demonstrated by D4a, so the binding cost is low).

*Runner-up, not counted above:* a `host.py`/`pairing.py` auth-gate test. It would demonstrate no
row in this ledger because the ledger mines identity and memory claims, but it closes the largest
untested surface in the repo (`host.py`, `pairing.py` appear in zero tests).

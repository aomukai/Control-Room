# Mercury orchestration contract — Stage 1 follow-up verification

Scope: verify the caller-side contract a Mercury client depends on to drive a
persistent conversational runtime in Control Room under the host-resolved
`profile="conversation"` gate. Three surfaces were named: the skill-management
surface, selective recall injection, and outbox/continuation integration.

Evidence base: source at `8ed0c3f` (with the follow-up fix below) and the
targeted tests listed under *Verification run*. Nothing in the Mercury checkout
was read or changed.

## Surfaces verified

### 1. Skill management

- `skills.SkillCatalog.builtin()` loads each skill's frontmatter only; the
  catalogue carries `name`/`description` and the full body is returned only by
  `read_skill`. A malformed skill file, an unknown name, or an empty name is
  refused.
- The catalogue is mounted per runtime, not per client:
  `Runtime._start_recall` builds it with `rollover=session.rollover_enabled`, so
  the `ripcord` skill is advertised exactly when a checkpoint/continuation is
  possible. `read_skill` is exposed through `TurnRecallServer` alongside
  `recall`, `inspect_memory`, `context_status`, `time_left` (and `ripcord` when
  rollover is enabled).
- No skill-management authorization changed in Stage 1: the surface is the
  pre-existing one, gated the same way as before.

### 2. Selective recall injection

- The host resolves and validates the selection: `POST …/native/start` accepts
  `profile` in `(None, "conversation")` and `recallIds` as a list of at most 16
  `[a-f0-9]{32}` ids, then forwards `profile`/`recall_ids` (host.py:575-592).
- The runtime couples recall to the profile: `Runtime.start` refuses
  `recall_ids` outside a conversation and durably binds a scopeless conversation
  identity separate from its execution grant.
- Resolution is per turn and forgiving: `Runtime._turn_recall` resolves each id
  through `conversations.library.inspect`, skips ids that are stale, foreign, or
  unreadable, and injects only the resolved entries.
- The injection does not rebuild the cached prefix: the block is appended as one
  extra `input` part of the turn (`native_runtime.py` `_run`, at `_turn_recall`)
  after the thread is resumed/started, never as a rewrite of the prompt.

### 3. Outbox / continuation integration

- Ownership is a durable column, not just wire state: `begin_native` records
  `continuation_owner` and `predecessor`; `finish_native` writes
  `continuation='pending'` in the same write as the terminal state, and only the
  host-owned case arms one (`_can_arm_continuation` requires
  `continuation_owner == "host"`). A caller-owned turn is reported ready but is
  never started by `rollover_ready`, and never recorded as pending — so the
  restart resolver cannot turn it into a host failure.
- The continuation is gated on the memory outbox, not on prose:
  `_sealed_checkpoint` requires both the `user` and `assistant` outbox rows of
  the turn to be `sealed` with a receipt before the checkpoint is considered
  ready, and verifies the reconstructed text against the turn's digest. A
  checkpoint that emitted no assistant text still arms if the host validated the
  payload.
- One starter per checkpoint: `Runtime.start(resume_from=…)` refuses a competing
  external start while the host owns the continuation, allows the host's own
  start (`own_continuation`), and lets a caller-owned checkpoint through. A
  continuation inherits its predecessor's owner unless the caller overrides it.
- After a host restart, a continuation recorded as `pending` is resolved to
  `failed` with a matching lifecycle event; a paused checkpoint's durable
  decision stays pending, visible, cancellable, and answerable from its snapshot.

## Gaps found

### G1 — host boundary accepted a recall selection outside a conversation (fixed)

`POST …/native/start` validated the *shape* of `recallIds` but not its coupling
to the profile, so a request with `recallIds` and no conversation profile passed
the host and was refused only deep in `Runtime.start`. That `ValueError` left the
handler as a generic **HTTP 500** ("The request could not be completed.") for a
request the host had just validated, instead of the boundary's 400.

Fix: host.py:587-591 raises `InputError("Recall ids are only valid for a
conversation.")` when a selection arrives without the conversation profile.
Covered by a new case in `StartRouteTest` (`…refuses_a_widening_profile_or_bad_recall_ids`).

### G2 — the caller-ownership contract test no longer ran (fixed)

`tests/test_rollover.py::HostContinuationTest` — the test that pins host-vs-caller
continuation ownership at the start entry point — built its `conversations` row
with positional `VALUES` (5 values) against the schema that now has 6 columns
(`profile`, added additively by `Runtime._initialize_db`). It errored with
`table conversations has 6 columns but 5 values were supplied` before running any
assertion. Fixed by naming the columns; the same fix was already applied to
`personal/tests/test_continuation_chain.py` and `test_pending_decisions.py`.

### G3 — a caller-owned continuation cannot be rebuilt after a host restart (reported, not fixed)

A caller-owned turn records its handoff durably (in the answer) and
`continuation_owner='caller'`, but no continuation snapshot. `Runtime.start`
resolves a `resume_from` predecessor only through the live session table
(`_get`), and `_recovered_predecessor` is used only on the non-`resume_from`
branch. After a restart, `start(resume_from=…)` therefore raises "Unknown turn
for this conversation." even though the durable-decision path
(`answer_decision`) does support restart. Mercury can drive its own resume only
within the process that ran the checkpoint.

Fixing this means persisting a caller-owned continuation snapshot (digest +
resume options) outside the decision path — a design change beyond Stage 1's
"gate and seams"; reported for the Mercury-side routing stage.

### G4 — the injected recall selection is not recorded as turn evidence (reported, not fixed)

The turn's provenance `retrievalIds` and `memory_events` are populated only from
the automatic excerpts, not from the host-injected `recall_ids`. The model does
receive the entries; the turn's durable record does not show it, so used/verified
attribution and the UI's memory-used view miss them. Recording them is a new
feature, not a Stage 1 foundation fix.

### G5 — a continuation replays no recall selection (reported, not fixed)

`session.resume` does not carry `recall_ids`, so a host-owned continuation, a
rollover resume, and an answered decision start with no caller-selected recall.
This is consistent with recall being per-turn; Mercury must re-send `recallIds`
on every start it drives.

## Verification run

After the last edit, with `PYTHONPATH=personal TMPDIR=/profile/ide-tmp`:

- `python3 -B -m unittest tests.test_rollover tests.test_skills` — 15 tests, OK
  (includes the restored `HostContinuationTest`).
- `python3 -B -m unittest personal.tests.test_native_conversation_profile personal.tests.test_continuation_chain`
  — 54 tests, OK (includes the new host-boundary refusal case).
- `python3 -B -m unittest personal.tests.test_pending_decisions` — OK (part of
  the same contract; run in the 76-test tri-run).

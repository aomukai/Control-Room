# Execution persistence audit — Control Room

**Scope.** Where the lifetime of a task, turn, delegation, tool invocation, background
process, result, decision or execution resource is tied to a model turn, a harness
session or the `control-room.service` process; what survives a context rollover, a
harness-session replacement and a service restart; and what successor sessions can
actually recover. Read-only, grounded in `personal/` at `main` = `a239a72`.

**Verdict.** Knowledge persists (Mycelium + the conversation store); *execution*
does not. Control Room already has a durable turn record, a sealed-checkpoint
protocol and a host-owned continuation state machine — but the live session object,
the agent process, its subagents, its event cursor and its notifications are all
process- or turn-scoped, and the durable half is *deliberately abandoned* at
startup rather than re-adopted. There is no record of an *assignment* at all.

---

## 1. The lifecycle as built

```
HTTP /native/start ─► Runtime.start()            ── durable: conversations.begin_native()
                       └─ _Session (in memory)          turns row: running, question, provenance
                          └─ worker thread ── _run() ── _AppServer.Popen(bwrap|codex|omp|bun)
                                              │            start_new_session=True; sandbox --die-with-parent
                                              ├─ _follow/_dispatch  (turn/events, approvals, steers)
                                              ├─ _checkpoint_capture  (partial answer → turns.answer, ≥2 s)
                                              └─ _finish_capture      (terminal row + continuation + handoff)
```

- One `_Session` per turn in `Runtime._sessions` (`native_runtime.py:598`), keyed by
  turn id, guarded by `_lock`; **no durable counterpart with live status**.
- One agent child per turn, killed as a **process group** at turn end
  (`native_runtime.py:359-379`, SIGTERM→SIGKILL; sandbox `--die-with-parent`,
  `agent_sandbox.py:196`), its volatile profile cleaned (`cleanup.py:83`,
  `_prune_sessions` `cleanup.py:56`).
- Durability lives in one sqlite store per mind (`chat-<scope>.sqlite3`):
  `turns`, `native_details`, `turn_provenance`, `outbox`, `pending_decisions`,
  `execution_grants`, `lifecycle_events`, `chats`, delegations-as-turns
  (`conversations.py:71-125`).
- Host object graph (`conversations`, `agents`, `runtime`, …) is built fresh in
  `main()` (`host.py:1612-1660`); nothing is restored from the previous process.

## 2. Resource ledger

| Resource | Owner | Lifetime | Destroyer | Successor can… |
|---|---|---|---|---|
| turn row / answer / steers / continuation | sqlite `turns` | durable | — | read; `recover()` rewrites `running`→`interrupted` (`conversations.py:389`) |
| provenance / checkpoint snapshot | `turn_provenance`, `pending_decisions.continuation` | durable | — | replay a **paused** decision (`_recovered_predecessor` `native_runtime.py:1410`) |
| `_Session` (status, approvals, steers, `thread_id`, `resume`, **events/cursor**) | `Runtime._sessions` `native_runtime.py:598` | process; evicted >32 (`:1195`) | process exit | **nothing** (`agents.owns()` `acp_runtime.py:1919` returns None) |
| event stream + `after` cursor | `_Session.events` `native_runtime.py:530` | process | process exit | **cannot replay** (`events()` `:1722`) |
| approval queue | `_Session.approvals` | turn | turn end | **cannot answer after restart** |
| agent child + everything it spawned (subagents, bash jobs, MCP) | `session.server` | turn | `close()` killpg `:359-379` | must be restarted |
| OMP subagent transcripts / root session JSONL | disk (`acp-profiles/…/.omp/agent/sessions/…`) | durable | **pruned next turn** unless kept (`cleanup.py:56`) | read *if still present* |
| delegation records | sqlite (as `chats`/`turns`) | durable | — | record-once at parent commit (`conversations.py:523`); excluded from the live feed (`:679`) |
| workbench journal + `thread_id` | disk + sqlite | durable | — | `session/load` reopens the journal (`omp_workbench.mjs:159`) |
| notifications | `Notifier` memory + `notify-send` | process | fire-and-forget (`notifications.py:42`) | **lost**; dedupe set never persisted (`:41,71-92`) |
| execution grant | sqlite `execution_grants` | TTL lease | expiry | valid |
| workspace grants | `workspaces.json` | durable | — | reloaded |
| core-registry client handles | memory (`core_registry.py:178`) | process | exit | rebuilt from config |
| tunnel systemd unit | host | beyond process | never by the turn | stays up |

## 3. Root causes for the observed symptoms

Each is classified **genuine limitation** (a real boundary) or **accidental
restriction** (an MVP shortcut with no need to persist).

**RC1 — Live turn identity is process memory. [accidental]**
`events`, `decide`, `steer`, `ripcord`, `rollover` all resolve `runtime = agents.owns(...)`
(`host.py:1179`), which scans `_sessions`; after a restart it is empty and only
`cancel`/`answer` work, via `orphan_decision` (`host.py:1226`). The durable turn row
already holds the state these routes need; nothing rehydrates a session object.
*Symptom:* "delegation and job identifiers become invalid after rollover";
successors reconstruct operational state by inference.

**RC2 — The host abandons its own continuation at startup. [accidental]**
`Conversations.recover()` rewrites every `turns.continuation='pending'` to `failed`
with reason *"The host restarted before the continuation started."*
(`conversations.py:407-416`), and any `pending_decisions.state='starting'` likewise
(`:420-432`). The checkpoint is still durable and sealed, but the digest + resume
options needed to re-arm it live only in `_Session.ripcord_digest` /
`session.resume`, or (for a pause) in the decision snapshot. *Symptom:* restarting
Control Room required the operator to reissue the assignment.

**RC3 — A rollover kills the execution environment, not just the context. [mixed]**
A rollover is "end this turn, start a successor"; ending the turn kills the process
group, so running subagents, bash jobs and MCP children die. Genuine: the successor
is a new process. Accidental: the killed work is not recorded as a *resumable
entity of the assignment* — only a best-effort prose `Aborted:` note in the
checkpoint (`_aborted_work` `native_runtime.py:1854`). *Symptom:* "context rollover
aborted running subagents", "entire batches of subagents had to be commissioned
again".

**RC4 — Delegation evidence is pruned. [accidental]**
`cleanup._prune_sessions` (`cleanup.py:56`) deletes every session JSONL except the
kept session on the next turn; subagent transcripts live in that set.
*Symptom:* "transcripts, partial results … became inaccessible".

**RC5 — Notifications are fire-and-forget. [accidental]**
`notifications.send` Popen's `notify-send` (`:42-54`) and the dedupe set is
in-memory (`:41,71-92`); a completion that fires while the operator is away, or a
re-delivery after a restart, is lost or duplicated. The durable fact (the outbox
capture) exists; the *delivery* has no durable queue. *Symptom:* completion events
do not reach the successor/operator.

**RC6 — The turn event stream has no durable log. [accidental]**
`_Session.events` is an in-memory list (`:530`); the durable `lifecycle_events`
table (`conversations.py:93-107`) records only checkpoint/steer facts and is not the
stream the UI reads. *Symptom:* a successor cannot replay what it missed.

**RC7 — There is no assignment or background-job entity. [genuine gap]**
The only first-class execution records are turns and (record-once, feed-excluded)
delegations. `/active-tasks` (`host.py:131`) merely merges durable owed turns with
live sessions; there is no objective, outstanding work, job list or result index
independent of a turn. *Symptom:* "background jobs disappeared during handoffs";
the brief's §2 has no home in the schema.

**RC8 — Agent sessions run inside the service cgroup. [genuine + design]**
Restarting `control-room.service` SIGKILLs the whole cgroup, including the agent
executing the maintenance assignment (documented in `STATUS.md`/workshop notes; the
deploy had to detach as a transient unit). systemd `KillMode` plus where the session
is spawned is an architectural choice, not a bug in a function.

## 4. Target architecture — Control Room owns the logical task

Principle: **the durable row is authoritative; a live session object is a cache
that can always be rebuilt from it.** Reuse the existing store and the existing
continuation machinery; add no second source of truth and keep Mycelium as the
knowledge/experience system (operational facts must not depend on semantic recall).

1. **Assignment record** (new table, keyed `mind + conversation`): objective,
   state (`active|paused|awaiting_user|completed|abandoned`), current turn,
   predecessor chain, outstanding work, decisions, job ids, result references. A
   turn becomes a *step* of an assignment, not the assignment. Populated from the
   existing checkpoint payload + `turns`/`pending_decisions` rather than replacing
   them.
2. **Jobs / delegations as durable rows** with lifecycle (`started|running|
   completed|failed|aborted|restartable`), written at start and finish, included in
   the live feed, referencing the on-disk transcript (which is retained, not
   pruned, while its assignment is open).
3. **Rehydrate on demand, never "not found".** `owns()` falls back to a synthetic
   session rebuilt from the turn row (as `_recovered_predecessor` already does for
   pauses), so `events`/`steer`/`cancel`/`rollover` answer after a restart.
4. **Durable turn event log + cursor** (extend `lifecycle_events` or a sibling
   table) so a successor replays missed events instead of losing them.
5. **Startup re-adoption instead of cancellation**: persist the checkpoint digest +
   resume options on the turn row; on start, re-arm pending continuations and
   resume `interrupted` assignments through the registry. Never silently fail.
6. **Durable notification/outbox delivery** (dedupe id persisted) so completion
   reaches the operator or the successor once.
7. **Run agent sessions outside the service cgroup** (systemd scope/transient unit
   or `KillMode=mixed`) so a maintenance restart does not kill live work; on start,
   re-adopt the survivors.

## 5. Staged plan (each stage: implement, test, prove on an isolated host, deploy)

- **Stage 1 — recovery truth.** Rehydrate sessions from durable rows; persist
  checkpoint digest/resume on the turn; startup re-arms pending continuations;
  durable turn event log + cursor. *Proof:* isolated host, restart mid-checkpoint,
  successor turn continues with no operator prompt.
- **Stage 2 — assignment + jobs.** Assignment table; job/delegation lifecycle rows
  and a status surface; transcripts retained while the assignment is open.
- **Stage 3 — non-destructive rollover.** A rollover ends a turn but the successor
  re-attaches to the assignment's recorded jobs and results.
- **Stage 4 — restart safety.** Agent sessions outside the service cgroup; on
  startup, re-adopt live work.
- **Stage 5 — durable delivery.** Notification/outbox queue with persisted dedupe.

Verification bar per stage: the stage's own focused unit tests (green before
deploy), plus an isolated-host proof that kills and restarts the host mid-assignment
and asserts the successor sees the objective, jobs, decisions and continuation —
the pattern already used for the stage-2d proof.

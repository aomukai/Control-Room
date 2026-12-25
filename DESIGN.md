# Design

Control Room is a local, single-operator AI IDE: one named mind, one active memory
store, core cards that bind a runtime and model, a browser UI, and a systemd user
service. `AGENTS.md` is the operating contract for agents working here; `README.md`
is the product reference. This file records **what we are building and why**,
`STATUS.md` records where we are, `TODO.md` what comes next.

## Goals

1. **Mercury — Hermes with Mycelium memory.** Start from the Hermes agent (skill
   learning; chat bridges for Discord, Slack, Signal) and replace its memory system
   with Mycelium, rather than writing a bridge-equipped agent from scratch.
   *Open:* whether to keep doctoring the Hermes-derived tree or port the bridges
   onto a smaller agent and drop the fork. Decision deferred (see `TODO.md`).
2. **Mycelium physically separate from Control Room.** The memory store lives in
   its own directory, at a path the user chooses. Removing or reinstalling Control
   Room must not destroy memory, and a fresh installation must be able to browse to
   and re-adopt an existing store. Control Room keeps using the same store through
   an explicit, guarded binding — never by owning the files in place.
   *Chosen for this installation:* `/mnt/data/mycelium/<mind>` — `ninereeds` for the
   live mind, `vesta` for the second — on the 916 GB data volume, while the Control
   Room data root stays on the system disk.
3. **One `workshop/` directory.** All scratch — worktrees, probes, backups, test
   data — lives under one root. GitHub is the version history; local disk is not.
   Anything outside `workshop/` must be explainable and safe to delete.

## Invariants

- One installation = one named mind + one active memory store. Every read, turn,
  capture and recovery operation is bound to the active store.
- Core cards are freely editable until sealed; **sealing is voluntary and
  reversible** — unseal the card to edit it again, or clone it for an independent
  editable copy — freezing every setting but the name so every later run and memory
  stays at the sealed configuration. Archive is a soft hide
  with provenance; cards are never hard-deleted. An unsealed card may change between
  runs, so each execution records whether its card was sealed at that time — a
  capability observation from an unsealed card may not describe the current one.
  A card may pin a **reasoning effort** on any route that names a model (endpoint,
  CLI or both); unset means the runtime's own default, and the host applies the chosen
  level wherever the runtime can carry it and never replaces an explicit setting with
  a default. An Oh My Pi card may also **delegate** individual roles to other sealed
  cards; sealing freezes those bindings with everything else, and each delegate runs
  at its own card's model, limits and effort.
- **Production runs a pinned checkout, never a working tree.** The pin is the
  `stable` branch, checked out at `/home/aomukai/Control-Room-stable`; the systemd
  drop-in points `ExecStart` at that checkout's `run.sh`.
- Mercury and Control Room are independent consumers of the same Mycelium
  implementation. Neither reads the other's data.
- Mycelium storage operations are journalled, not transactional across steps: each
  step is recorded before it can be observed, an interruption leaves a recoverable
  journal rather than a half-applied store, and recovery discards an unfinished
  relocation instead of guessing. Destructive steps stay explicit and confirmed, and
  a relocation never consumes its source.

## Delivery rule

One functional patch at a time: **implement → test → deploy → verify**, then start
the next. A patch reaches production by cherry-picking its reviewed commit(s) from
`main` onto `stable`; the operator restarts the service manually and confirms
normal operation before the next patch. Nothing else rides along in a deployment.

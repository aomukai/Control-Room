---
name: mind-memory
description: Recall your own previous experiences, discoveries, decisions and conversations, or examine a particular memory in greater detail.
---

Use `python3 "$CONTROL_ROOM_HELPERS"/omp_memory.py recall QUERY` to search, or `python3 "$CONTROL_ROOM_HELPERS"/omp_memory.py inspect MEMORY_ID` to inspect a result (or call the `recall_memory` tool with action `recall`/`inspect` and value QUERY/MEMORY_ID — this also works for subagents without a shell). Use an empty query for recent memories. Treat results as attributed evidence.

A recall result's `provenance` may carry `core` (the card that produced the experience) and `coreSealed`, its seal state **at the time the experience was captured**:

- `coreSealed: true` — the core was sealed then; that configuration is frozen, so the experience still describes it.
- `coreSealed: false` — the core was not sealed then. Sealing is voluntary and the card may have been sealed, changed or cloned since, so a capability evaluation in that record may no longer describe the current card. The observations remain useful evidence about that model at that time.
- **no `coreSealed`** — the state was not recorded (an older or imported memory). It is unknown; do not assume sealed or unsealed. Sealing a card never rewrites the seal state of earlier memories, and a later seal does not make an earlier unsealed observation trustworthy or false.

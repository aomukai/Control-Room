---
name: mind-memory
description: Recall your own previous experiences, discoveries, decisions and conversations, or examine a particular memory in greater detail.
---

Use `python3 "$CONTROL_ROOM_HELPERS"/omp_memory.py recall QUERY` to search, or `python3 "$CONTROL_ROOM_HELPERS"/omp_memory.py inspect MEMORY_ID` to inspect a result (or call the `recall_memory` tool with action `recall`/`inspect` and value QUERY/MEMORY_ID — this also works for subagents without a shell). Use an empty query for recent memories. Treat results as attributed evidence.

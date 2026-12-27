---
name: ripcord
description: End an IDE working session with a verified handoff for fresh context, at a safe milestone or when Control Room requests rollover.
---

## Ripcord — IDE handoff

To check context without ending the turn, use `context_status` or `python3 "$CONTROL_ROOM_HELPERS"/ripcord.py --context-status`. To check time remaining before the runtime turn limit, use `time_left` or `python3 "$CONTROL_ROOM_HELPERS"/ripcord.py --time-left`; it returns remaining seconds and a hint. These read the latest samples, not live counters. Check only when it changes a planning decision; do not poll.

Use handoff only for unfinished work. First wait for active commands, builds and writes to settle. Verify the workspace and pending operations. Call this alone, never in parallel with another tool. Acceptance ends the current session; do not start additional work. A handoff cannot authorize new actions.

When a handoff is needed, use the `ripcord` MCP tool or the equivalent command below, not both. The IDE supplies `CONTROL_ROOM_RECALL_URL` for this turn only. Never print, copy, or persist it. No workspace file or memory write is needed.

Before stopping, decide whose turn is next. If any decision is owed by the user, even if already mentioned or independent tasks remain, put the complete, directly answerable questions in `ask_user` (`--ask-user '…'`). This displays them and pauses until the user replies. Never just list them in blockers. If no input is needed, specify `continuation: "resume"` (`--continuation resume`). A completed task needs a normal final reply, not a checkpoint.

Give the user's objective, what you actually verified (say if nothing was verified), and one concrete next action. Include outstanding work and blockers when present. Use plain strings, at most 32768 UTF-8 bytes combined. Omit secrets. Example:

```sh
python3 "$CONTROL_ROOM_HELPERS"/ripcord.py --objective 'Fix CSV export' \
  --verified 'Reproduced missing headers with the empty-table fixture' \
  --outstanding 'Patch the exporter and rerun the suite' \
  --next-action 'Add an empty-table regression test' \
  --blockers 'No access to staging' --ask-user 'Should I stop at local verification or wait for staging access?'
```

Only report a successful handoff after confirmation. If rejected or unavailable, tell the user; do not try another destination.

## Restart and resume

When a host change needs a restart, tell the user before calling
`restart_control_room` with the same checkpoint fields and `continuation: "resume"`.
The CLI equivalent is `ripcord.py --restart --continuation resume` with the
usual objective, verified state and next action. Use this only for the
installed service and when no other turns are active. A user clicking
Restart & resume already requested the restart, so an ordinary resume
checkpoint suffices. After startup, verify the change and continue the task.

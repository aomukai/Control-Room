# Hermes runtime dependency store

Per-conversation ACP profiles must not each carry their own copy of the Hermes runtime
toolchain. This note records the measured cause, the shared-store design, and the
operator procedure that migrates an existing data root without touching memory,
history, conversation state or user scratch.

## What was measured

Live data root `/home/aomukai/.local/share/control-room/personal`:

| path | size |
| --- | --- |
| `acp-profiles/` | 47 GB (`du`, hard links counted once) |
| `acp-profiles/omp-card-e941a402cc9de7fe69299d2e/` | 43 GB (94 profiles) |
| …`/<chat>/.hermes/tools/` | 1.570–1.576 GB per profile, 20 profiles ⇒ 31.4 GB |
| …`/<chat>/.hermes/cache/uv/` | up to 400 MB per profile, 25 profiles ⇒ 8.0 GB |
| …`/<chat>/.hermes/installs/<key>/` | 0.92–1.84 GB per profile, 20 profiles ⇒ 19.3 GB |
| …`/<chat>/.hermes/{SOUL.md,memories,skills,sessions,pairing,...}` | kilobytes |

Totals are sums of file sizes per profile (`report`); the uv download cache
(`cache/uv/archive-v0/`) is hard-linked into the venvs under `installs/`, so `du` on
`acp-profiles/` is below the 31.4 + 8.0 + 19.3 GB sum. Every `tools/` inode, by contrast,
has no link outside its own tree — a 2026-12-20 scan found zero survivors — so reclaiming
`tools/` frees its whole allocation (`reclaimable_bytes`).

`.hermes/tools` appears in profiles of two of six runtimes
(`omp-card-e941a402cc9de7fe69299d2e`: 24 homes, `omp-model-91c49051d7acfa270dd7f44f`: 2).
Files are byte-identical across profiles (md5 spot-checks of `chromium-1254` match) and
carry distinct inodes: real copies, not hard links.

## Why it happens

`personal/acp_runtime.py` launches every ACP turn with

```python
env = {"HOME": "/profile", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", ...}
```

`HOME=/profile` is what gives a conversation its isolation. The Hermes CLI derives its
data root from the home (`hermes_constants.get_hermes_home()` → `$HOME/.hermes`) and its
dependency manager, PM, derives its store from that root (`pm/paths.py:store_root` →
`<root>/tools`; `pm/environments.py:installs_root` → `<root>/installs`). Nothing in the
launch environment names a shared store, so each profile provisions the pinned toolchain,
a per-checkout venv and a fresh download cache into itself.

Control Room does not install these assets; the agent provisions them on first launch
inside the profile. That is why the profiles differ only in their `.hermes` payload.

## Design

A single, host-owned, versioned store per data root, bound **read-only** into every
conversation sandbox:

```
<data-root>/hermes-runtime/
  current -> generations/<key>      # atomic symlink, the only published selection
  generations/<key>/                # the PM tool store: facts.json + pinned tool dirs
```

* `key = sha256(target triple + sha256(pm/lock.json) + realpath(checkout))[:16]`. A Hermes
  update, a new platform or a different checkout yields a different key; old generations
  stay until an operator reclaims them, so rollover is never a redeploy.
* The generation is accepted only after `scripts/tool_store_pins.py <checkout> <generation>`
  exits 0 — PM's own "this store holds this checkout's pins" oracle.
* Publication is an **independent copy**, never a hard link: `_copy_tree` reflinks each
  file (Linux `FICLONE`) where the filesystem supports it and byte-copies otherwise, so a
  generation never shares an inode with a writable profile file. `promote --apply` refuses
  to publish a staging tree that aliases the source store's inodes.
* `hermes_store verify` scans every other path under the data root and lists any file that
  still aliases a generation inode (a stale hard-linked `.hermes/tools`, an `installs/`
  venv, a `cache/` blob, an `ide-tmp/` file). Any listed path means a writable profile can
  rewrite the bytes every sandbox executes; the promotion is not isolated until it is
  empty.
* `ACPRuntime._launch` adds the resolved generation to the `settings` list passed to
  `sandbox_command`, which emits `--ro-bind`, and exports
  `HERMES_RUNTIME_DIR=/runtime/hermes-tools`. PM's `store_root()` honours that override, so
  every profile reads the same pinned toolchain and none can write it.
* No validated generation ⇒ `hermes_store.bindings()` returns `None`, the launch is byte-for-byte
  what it is today, and the per-profile behaviour continues. Sharing is enabled by the
  migration, never assumed.
* `HOME=/profile` and therefore `$HERMES_HOME=/profile/.hermes` are unchanged: sessions,
  `state.db`, memories, skills, logs, pairing, cron, credentials and `ide-tmp` scratch stay
  per conversation and writable. Isolation is the per-conversation profile, exactly as
  `personal/cleanup.py` already documents.
* Read-only is the security property, not an optimisation: a writable store shared by two
  sandboxes would let one conversation plant an executable another executes. If an agent
  needs a tool the generation lacks, the install fails loudly and the operator extends the
  store host-side; the sandbox never widens the shared surface.

## Space accounting

Stage 1 removes **only** the per-profile `.hermes/tools` trees, 31.4 GB of the 47 GB. The
`cache/` trees (8.0 GB) and `installs/<key>` venvs (19.3 GB) are **not** touched by
`reclaim`; a new conversation still provisions them. Do not read 47 GB as the stage-1
saving.

`reclaim` and `report` also print `reclaimable_bytes`: the **allocated** space that
deleting each `tools` tree actually frees, from `st_blocks` rather than `st_size`. An inode
whose link count exceeds the number of links inside its `tools` tree has a survivor
elsewhere — a `tools` file hard-linked into an `installs/` venv or `cache/` blob, another
profile, or a generation published by the old hard-link promotion — so it contributes zero.
(The live cache↔installs sharing above lives outside `tools/`, so it does not affect this
figure.) On a data root still carrying a hard-linked generation, `reclaimable_bytes` is near
zero and removing a `tools` tree frees nothing; republish the generation as copies
(`promote --apply`), confirm with `verify`, and re-read `report` before expecting any
saving. `bytes` (apparent size) is kept beside it: it is the monotone sum of link counts and
will overstate the gain.

Measured on the live data root (2026-12-20, before any promotion): 20 profiles carry a
`tools` tree, 31.422 GB apparent / **31.996 GB allocated, all of it reclaimable** — no
`tools` inode had a link outside its own tree, so `installs/` and `cache/` did not alias
`tools/`. The stage-1 saving is therefore 32.0 GB, not the 31.4 GB apparent total.

| class | stage | saving |
| --- | --- | --- |
| `.hermes/tools` (20 trees) | **stage 1**, `reclaim --apply` | 31.996 GB allocated (31.422 GB apparent) |
| `.hermes/cache` (25 trees) | deferred; pure download cache, no functional loss | 8.0 GB |
| `.hermes/installs/<key>` (20 venvs) | stage 2, needs `HERMES_INSTALL_STATE_DIR` + a launcher-chosen interpreter | 19.3 GB |

## Staged deployment (approval gated)

Every `--apply` needs operator approval and no Control Room host live: `reclaim` refuses
while `personal-host.lock` is exclusively held. Otherwise nothing before an `--apply`
writes to the data root. `promote`/`reclaim` require `--hermes-root`
(or `CONTROL_ROOM_HERMES_ROOT`); no checkout path is defaulted in code. No service restart
is performed by this tool.

```sh
cd /workspace
D=/home/aomukai/.local/share/control-room/personal
H=/home/aomukai/mercury

# Stage A1 — report (read-only): sizes, generations, per-profile payloads.
PYTHONPATH=personal python3 -m hermes_store report  --data-root "$D" --hermes-root "$H"

# Stage A2 — promote plan (read-only): which profile store, the generation key, bytes.
PYTHONPATH=personal python3 -m hermes_store promote --data-root "$D" --hermes-root "$H"
# Stage A3 — publish `current` -> generations/<key> (independent copies, alias-checked
#            and validated first).  [operator approval]
PYTHONPATH=personal python3 -m hermes_store promote --data-root "$D" --hermes-root "$H" --apply
# Stage A4 — verify (read-only): no writable path aliases the generation's inodes.
PYTHONPATH=personal python3 -m hermes_store verify  --data-root "$D"   # aliases: [], exit 0
# Also: shared=true, current names the checkout's key, reclaimable_bytes is real.
PYTHONPATH=personal python3 -m hermes_store report  --data-root "$D" --hermes-root "$H"

# Stage B — verify a NEW session does not provision tools, and a RESUMED one still runs.
#   B1 fresh: open a new conversation in the Hermes core, run a tool.
#      find "$D/acp-profiles" -maxdepth 4 -path '*/.hermes/tools' -type d   # new chat absent
#      du -sh "$D"/acp-profiles/<runtime>/<new-chat>                        # kilobytes, not ~1.6 GB
#   B2 resumed: reopen an existing conversation that had tools, run a tool (e.g. node -v).
#      du -sh "$D"/acp-profiles/<runtime>/<old-chat>/.hermes/tools          # unchanged
#   Only if both pass:

# Stage C — reclaim plan (read-only), then apply.  [operator approval]
PYTHONPATH=personal python3 -m hermes_store reclaim --data-root "$D" --hermes-root "$H"
PYTHONPATH=personal python3 -m hermes_store reclaim --data-root "$D" --hermes-root "$H" --apply
```

Within a sandbox the store appears at `/runtime/hermes-tools` with
`HERMES_RUNTIME_DIR=/runtime/hermes-tools`; Mercury's `pm.environments.store_root()`
returns that path and never `$HOME/.hermes/tools`, so a Hermes core can execute the pinned
toolchain without provisioning one. `installs/` is resolved from `HOME` as before
(`pm.environments.installs_root()`), which is why the venv and download cache stay per
conversation until stage 2.

## Rollback

Both subcommands only ever touch `<data-root>/hermes-runtime/` and
`<profile>/.hermes/tools`; nothing else is a candidate.

* **Before `reclaim --apply`** — remove or repoint `<data-root>/hermes-runtime/current`
  (or delete `<data-root>/hermes-runtime/`). The next launch finds no validated generation,
  `bindings()` returns `None`, and the launch reverts byte-for-byte to per-profile
  provisioning. The never-touched profiles are already in that state.
* **After `reclaim --apply`** — the per-profile `.hermes/tools` are gone. Remove
  `<data-root>/hermes-runtime/` too; each affected conversation re-provisions its own
  tools on its next launch (network needed, ~1.6 GB each). Memory, sessions, `state.db`,
  history, skills and `ide-tmp/` are untouched either way, so no conversation loses
  state.
* The generation is an independent copy (reflink or byte copy) of the source profile's
  files, so removing `hermes-runtime/` frees the generation's own blocks and never a
  profile file. A generation published by the old hard-link promotion is the exception —
  `verify` lists those aliases so they can be republished.

Preserved by construction: memory stores (`*.sqlite3`), Mycelium data, conversation and
turn history, `.hermes/{sessions,state.db,memories,skills,logs,pairing,cron,SOUL.md}`,
`.omp/agent/sessions`, `ide-tmp/`, and every file outside a `.hermes/tools` tree.
`reclaim` re-checks the resolved parent chain before each unlink and refuses anything that
is not `<data-root>/acp-profiles/<runtime>/<conversation>/.hermes/tools`.

## Stage 2 (not yet automated)

`installs/<key>` (272–671 MB per profile) is a per-checkout venv built on top of the shared
store's interpreter. PM reserves `HERMES_INSTALL_STATE_DIR` for exactly this read-only
case — a launcher names the state folder it prepared, the sandboxed process selects it and
`refuse_dependency_change()` refuses any rebuild — but the host must then start the turn on
that venv's interpreter and `PYTHONPATH`, which is a larger change to how a turn is
launched. `cache/uv` is a pure download cache; it can be reclaimed now without functional
loss and, once the shared store exists, is only re-filled by an explicit install.

## Code

* `personal/hermes_store.py` — store resolution, pin validation, promotion, reclamation,
  CLI. Stdlib only.
* `personal/acp_runtime.py` — `ACPRuntime._launch` binds the validated generation read-only
  and exports `HERMES_RUNTIME_DIR`.
* `personal/tests/test_hermes_store.py`, `personal/tests/test_hermes_store_binding.py`.

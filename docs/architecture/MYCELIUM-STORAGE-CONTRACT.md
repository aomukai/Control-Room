# Mycelium storage — implementation contract (stage 1)

**Companion to:** `docs/architecture/MYCELIUM-STORAGE-LIFECYCLE.md` (v1.0, the specification).
**Status:** Stage 1 — inventory and contract. **Operator-accepted 2026-12-21**, with the C1–C6
clarifications recorded in §10; the §12 sequence is authorized for implementation. This document
itself makes no code change. Production migration, deletion of existing data, live-service restarts
and pushes each still require separate approval.
**Rule of this document:** where the specification names a mechanism, this document either maps it
onto an existing implementation (with evidence) or names the concrete new interface. Decisions below
are settled; conflicts are flagged in §10 and were the only things that still needed a human call.

Every factual claim about the current system carries a `path:line` citation. Claims that are
reasoning rather than observation are marked `[INFERENCE]`.

---

## 1. Inventory — what exists today

### 1.1 The single data root

Control Room has exactly one mutable root today, chosen at install time and passed to the host as
`--data-root`:

- `personal/host.py:1276-1277` — default `$XDG_DATA_HOME/control-room/personal` (fallback
  `~/.local/share`), overridable by flag.
- `service.py:69,73,198` — the systemd unit records and passes it.

Live instance (`/home/aomukai/.local/share/control-room/personal/`), classified:

| Entry | Class | Notes |
| --- | --- | --- |
| `2369150e….sqlite3` (309 MB) | **durable memory** | the one authoritative Mycelium store; SQLite + `-wal`/`-shm` |
| `chat-2369150e….sqlite3` (36 MB) | durable, but *conversation* state | capture receipts, provenance, transcript index |
| `workbench-<id>.sqlite3` (absent here) | durable conversation state | referenced at `personal/memories.py:600` |
| `dream-plan-<id>.json` | durable conversation state | Dream Mode plan, `personal/memories.py:606` |
| `control-room.sqlite3` (49 KB) | **registry** | catalog, `application_id 0x43524D31` (`personal/memories.py:22,146`) |
| `core-presets.sqlite3`, `core-presets-pre-v030.backup` | configuration | card definitions |
| `openai-compatible.json`, `agent-settings.json`, `provider-templates` store | configuration | provider endpoints, incl. secrets |
| `browser-pairing.sqlite3` | **credential** | pairing key + port (`personal/pairing.py:34`) |
| `chatgpt-auth.json` | **credential** | OAuth material |
| `workspaces.json`, `workspace-mounts.json` | configuration | grant roots, mount bindings |
| `simple-chat.sqlite3`, `native-conversations.sqlite3`, `acp-*.sqlite3`, `omp-sdk-*.sqlite3` | runtime state | per-runtime conversation bookkeeping |
| `acp-profiles/`, `native-profiles/`, `omp-sdk-profiles/`, `agent-git/` | runtime state | per-conversation profiles; `acp-profiles` is 47 GB (`docs/architecture/PER-PROFILE-TOOLCHAIN-RECLAIM.md`) |
| `dream_scheduler.json`, `personal-host.lock` | runtime state | scheduler cursor, single-host lock |
| `../backups/<date>-<label>/` | **manual backup** | copies of catalog/chat/core-presets only — **the 309 MB memory store is not in any of them** |
| `/home/aomukai/backups/preconsolidation-*.sqlite3` | **manual backup** | the only memory-store backup; out of band, unverified, undated by any code |

Consequence: durable memory, conversation state, registry, credentials and 47 GB of regenerable
toolchain share one directory. The specification's §3.1 separation is a real requirement, not a
preference — and a naive archive of the data root would carry pairing keys and OAuth material
(specification §3.2's exclusion rule).

### 1.2 Identity, registry and naming

Already implemented, and permanent in the sense the specification §2 requires:

- `mycelia(id, name, normalized_name)`, `identities(id, name)`,
  `identity_bindings(scope → mycelia.id, identity → identities.id)`, `personal_ai(singleton=1, scope,
  source_scope)` — created in the catalog at `personal/memories.py:155-166`.
- Identity id and store id are both minted `uuid4().hex` (`create_scope` `personal/memories.py:321-322`,
  `add_mind` `:433,459`, `restore_mind` `:570`).
- **Renaming changes only the display name**: `rename_personal_ai` (`personal/memories.py:284-301`)
  updates `identities.name` and explicitly preserves the store, scope id and identity id.
- One active mind per installation, chosen by `personal_ai`; additional minds exist registered and
  inactive, switchable (`switch_mind`, `personal/memories.py:470`).
- Name collisions are rejected on the NFKC-casefolded key `name_key` (`personal/memories.py:63-64`),
  including against `--attach` names (`:445-448`).
- `minds()` (`personal/memories.py:378`) already returns per-mind name, identity, store path validity,
  memory count and breakdown — the data behind the Minds dialog.

### 1.3 Root invariants already enforced

`Library.__init__` (`personal/memories.py:106-151`) refuses a root that is not private (0700, `:143-145`),
not empty-without-a-catalog (`:146-151`), inside any git checkout, or not separate from the memory
source (`:107-118`). `checked_path` (`:66-71`) rejects any path that is not its own `realpath` —
**a symlinked root is refused** — and `checked_database` (`:73-82`) requires a regular file with
`st_nlink == 1`.

### 1.4 Existing recovery machinery (reuse; do not duplicate)

- `scan_anomalies()` (`personal/memories.py:501`) — `unregistered | missing | invalid | orphan`.
- `restore_mind()` (`:527`) — register a leftover store as a mind.
- `delete_anomaly()` (`:581-607`) — refuses the active mind; deletes store, `chat-*`, `workbench-*`,
  `dream-plan-*`.
- Routes `/api/minds`, `/api/minds/switch`, `/api/minds/restore`, `/api/minds/delete`
  (`personal/host.py:504-536`), with a 409 lease check that blocks switching while anomalies exist.
- Note: an orphan store carries `"name": ""` (`:523`) because identity lives only in the catalog.
  This is the concrete defect a per-mind manifest fixes (§4).

### 1.5 Runtime/scratch machinery already implemented

- Per-conversation profile directories: `acp-profiles/<runtime>/<conversation>`,
  `native-profiles/…`, `omp-sdk-profiles/…` (`personal/acp_runtime.py:641,1390`,
  `personal/native_runtime.py:648`).
- Scratch inside the profile: `<profile>/ide-tmp`, exposed as `HOME`+`TMPDIR`+`TMP`+`TEMP` for
  confined execution (`personal/agent_sandbox.py:343`) and as `TMPDIR` for native execution
  (`personal/native_runtime.py:763`); `shell_environment_policy.excludeTmpdirEnvVar` is already set
  (`personal/native_runtime.py:2189`), so the specification's §3.3 security caveat is honoured in code.
- Lifecycle: `cleanup.py` removes caches/logs after a turn and on startup sweep, and **deliberately
  preserves `ide-tmp`** (`personal/cleanup.py:12-16,98`).

### 1.6 Backup, migration, volume identity: absent

- No `tarfile`/`zipfile`/archive/restore code anywhere in `personal/` (only `tools/package.py`, which
  builds release bundles).
- No scheduler except Dream Mode's (`personal/dream_scheduler.py`).
- No volume/mount identity for the data root. The reusable precedent is `personal/workspaces.py:80,208,228`,
  which pins `(st_dev, st_ino)` to detect a substituted path.

### 1.7 Settings surface

One `#settings-view` panel (`personal/public/index.html:301`) with sequential sections: Core cards
(`:306`), Memory creation (`:354`), Dreaming (`:392`), OpenAI-compatible providers (`:424`), Provider
templates (`:453`), Appearance (`:470`), Agent chat (`:588`), Active tasks (`:682`), Chat (`:702`).
Minds, "Leftover memory stores found" and Restore are dialogs (`:793,813,823`), driven by
`personal/public/minds.js`. Per-feature modules are loaded with `defer` from `personal/public/index.html:20-26`.

- **No storage, backup or runtime-file UI exists**: no occurrence of backup/retention/data-root/disk
  strings in `personal/public/*.{js,html,css}`.
- **The "Memories" entry is the Workbench Memory view**: sidebar button titled *Memory*
  (`personal/public/index.html:43-47`), panel `#workbench` (`personal/public/index.html:200-229`) with *Give it a memory*, *Recall*
  and *Ask from memory*. It is a **read/write** surface: search `GET …/memories?q=` and inspect
  `GET …/memories/<id>` (`personal/public/app.js:270,316`), and **write** `POST …/memories`
  (`personal/public/app.js:436`), backed by `MEMORY_ROUTE` and `EXPLORE_ROUTE`
  (`personal/host.py:39,43`).

### 1.8 Mercury channel

Two directions already exist and both are narrow:

- **Control Room → Mercury**: `MERCURY_SETTINGS_ROUTE = /api/mercury-settings/(cores|select)`
  (`personal/host.py`), implemented by `personal/mercury_settings.py` against Mercury's loopback tool
  proxy (`CONTROL_ROOM_MERCURY_PROXY`, default `http://127.0.0.1:8878`), forwarding this host's own
  session cookie.
- **Mercury → Control Room**: `personal/core_registry.py:60-133` (`_pairing` `:74`, `request` `:98`),
  which reads the registry's
  `browser-pairing.sqlite3` read-only and authenticates with an HMAC session cookie
  (`control_room_session_<port>`) plus the loopback `Host` header.

### 1.9 Data classes and their owners (contract table)

| Data | Owner | Moves with | Backup |
| --- | --- | --- | --- |
| Authoritative memory store `<id>.sqlite3` | the mind | yes | yes, required |
| Per-mind manifest (new, §4) | the mind | yes | yes, required |
| Registry/catalog `control-room.sqlite3` | installation | no (stays at data root) | yes |
| Conversation state `chat-*`, `workbench-*`, `dream-plan-*` | installation, per mind | no | yes |
| Runtime profiles, caches, `ide-tmp` | installation, per conversation | no | no |
| Config (`openai-compatible.json`, presets) | installation | no | optional |
| Credentials (`browser-pairing.sqlite3`, `chatgpt-auth.json`) | installation | no | **never** |

---

## 2. Decisions taken (settled — do not re-open)

| # | Decision |
| --- | --- |
| D1 | The store is addressed through a **single resolver**, not by constructing flat filenames. A per-mind `manifest.json` is the on-disk authority for the mind's relative store path; the registry holds only ids and the root. |
| D2 | `mycelium/` is a **Mycelium root**, not a second Control Room data root. The catalog, chat/workbench/dream state, config, credentials and runtime profiles **stay at `--data-root`**. |
| D3 | A new `--mycelium-root` (default: the current data root, i.e. today's behaviour) is introduced. Migration is **store-only**. Moving the whole data root is out of scope for this contract. |
| D4 | **Legacy layout remains valid**: `--mycelium-root` equal to `--data-root` keeps `<root>/<id>.sqlite3` working. Conversion is per mind, operator-initiated, and reversible until the archive step. |
| D5 | Settings live in Control Room. Mercury's view is **read-only**, fed by Control Room over the already-established pairing-HMAC channel (§10.3). |
| D6 | The **Memories entry relocates into Settings with every capability retained**: Save memory (`POST …/memories`), search (`GET …/memories?q=`), inspection (`GET …/memories/<id>`). Nothing is removed or reduced in this stage. |
| D7 | Memory editing and Dream-reviewed correction proposals remain future work and are explicitly **not** part of this contract (`specification §7`). |
| D8 | Two scratch trees, one policy each. **Profiles** (`{acp,native,omp-sdk}-profiles/<conversation>`, incl. `ide-tmp`) stay per **conversation** and keep the `PER-PROFILE-TOOLCHAIN-RECLAIM.md` lifecycle. **Per-mind task scratch** is a separate tree for agent-generated temporary artifacts, one directory per task, rooted at `<data-root>/scratch/<mind-id>/<timestamp>-<task-id>/` — **never inside `M`**, so disposable runtime files can never enter the permanent Mycelium store, a manifest, or an archive. Both trees are inventoried and managed from Settings (§8.3). |
| D9 | Loss of the root must never create a replacement mind. Detection is volume identity + manifest presence (§5.4), not "directory looks empty". |

---

## 3. Storage layout contract

### 3.1 Roots

```
--data-root       D   installation state: catalog, chat-*, config, credentials, profiles
--mycelium-root   M   minds: one directory per mind (default: M == D, legacy flat layout)
--backup-root     B   archived snapshots (default: B == M/backups, per specification §3.2)
```

`M` and `D` may be equal (today's installation). They must never nest: `M` inside `D` or `D` inside
`M` is rejected, as is either inside a git checkout or the memory source checkout (existing
invariants, §1.3). Both must be private (0700); when `M == D` the existing single check applies.

### 3.2 Per-mind directory

```
M/
└── <slug>/                    stable, derived once at conversion, never auto-renamed
    ├── manifest.json          §4
    ├── store.sqlite3          the authoritative store (+ -wal/-shm at rest: none)
    └── archive/               optional: dated pre-migration copies (never recursive)
```

`slug`: `name_key(name)` transliterated to `[a-z0-9-]`, collision-suffixed `-2`, `-3`; stored in the
manifest and in the registry. A rename changes the display name only — the directory is **not**
renamed (specification §2). The registry, not the directory name, is the identity join.

### 3.3 Legacy and new minds coexist

A registry row carries its layout: `legacy` (`D/<id>.sqlite3`) or `manifest` (`M/<slug>/`). New minds
created after `M` is configured use `manifest`. Unmigrated minds keep working and are reported as
`legacy` in the UI; the specification's §4 upgrade notice derives its list from exactly this field.

### 3.4 Filesystem constraints to encode

- `M` must be POSIX-private. On Linux, filesystems without POSIX modes (NTFS/exFAT/typical network
  mounts) **cannot** host `M` — the existing 0700 test refuses them (`personal/memories.py:143-145`).
  The setup flow must say so and offer such a volume as a **backup** destination only. `[INFERENCE]`
  This follows from the current check; it is not currently reported to the operator.
- Symlinked roots are refused by `checked_path` (`personal/memories.py:66-70`). The setup flow must
  resolve real paths and explain the refusal instead of failing with a raw `ValueError`.

---

## 4. `manifest.json` contract

Purpose: make a mind's directory self-describing so that a copied directory is identifiable,
attachable and restorable without the registry — the hole that produces nameless orphans today
(`personal/memories.py:523`).

```json
{
  "kind": "control-room.mycelium",
  "version": 1,
  "id": "<32-hex store id == mycelia.id>",
  "identity": {"id": "<32-hex>", "name": "<display name at last write>"},
  "created": "<RFC3339 UTC>",
  "updated": "<RFC3339 UTC>",
  "store": {"engine": "sqlite", "path": "store.sqlite3", "format": "<store schema id>",
            "bytes": 0, "integrity": "<sha256 of store at last verified write>"},
  "conversationState": {"chat": "chat-<id>.sqlite3", "workbench": "workbench-<id>.sqlite3"},
  "origin": {"kind": "native|attached|migrated", "source": "<path|uri|null>",
             "migratedAt": "<RFC3339|null>"},
  "volume": {"dev": 0, "label": "<optional>"}
}
```

Rules:

1. **Write order is normative**: manifest is written **after** the store is durable and verified, and
   before the registry switch. A manifest whose `integrity` does not match the store means
   *interrupted write*, not corruption → the mind is reported `unverified`, never silently re-opened.
2. `version` gates compatibility exactly as the specification §4 demands: an unknown `version` is a
   clear error, never a reason to mint a replacement store.
3. `id` must equal `mycelia.id`. A manifest whose `id` disagrees with its registry binding is an
   anomaly, not a rename.
4. `identity.name` is a *snapshot* for human recognition only; `identities.name` in the catalog stays
   authoritative. Renaming refreshes the manifest opportunistically.
5. `conversationState` paths are relative to the mind directory **only when conversation state moves
   with it** (not in this stage): leave the field out for now, and keep `chat-*` at `D`.
6. The manifest contains **no credentials and no transcript text**.
7. `--attach Name=/abs/path/store.sqlite3` (existing, `personal/memories.py:181-196`) stays as-is for
   read-only snapshots. Attaching a *directory with a manifest* is the new, preferred path; a bare
   store file keeps working and is registered `origin.kind = "attached"`.

---

## 5. Path resolution and registry contract

### 5.1 The resolver

One function replaces every flat-filename construction:

```python
Library.store_path(scope) -> Path          # legacy: root/<scope>.sqlite3 ; manifest: M/<slug>/store.sqlite3
Library.state_path(scope, kind) -> Path    # kind ∈ {chat, workbench} — stays at D until migration of state is scoped in
Library.manifest_path(scope) -> Path | None
Library.layout(scope) -> "legacy" | "manifest"
```

Call sites to migrate (all currently build `self.root / f"…"` or `Path(library.root) / f"…"`):

- `personal/memories.py:308, 313, 323, 342, 359, 389, 434, 445, 482, 511, 533, 534, 600, 606, 617, 663`
- `personal/conversations.py:357, 416`
- `personal/memory_associations.py:87`

The catalog path (`personal/memories.py:146`), config stores, `simple-chat.sqlite3`
(`personal/simple_chat.py:375`), `native-conversations.sqlite3` (`personal/native_runtime.py:648`) and
`acp-*.sqlite3` (`personal/acp_runtime.py:601,1395`) are **not** affected — they belong to `D`
(decision D2).

### 5.2 Registry additions (catalog, `D/control-room.sqlite3`)

```sql
ALTER TABLE mycelia ADD COLUMN layout TEXT NOT NULL DEFAULT 'legacy';  -- 'legacy' | 'manifest'
ALTER TABLE mycelia ADD COLUMN slug TEXT;                             -- directory under M
ALTER TABLE mycelia ADD COLUMN manifest_fingerprint TEXT;             -- for anomaly detection
CREATE TABLE IF NOT EXISTS storage_settings (            -- singleton row
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    mycelium_root TEXT, backup_root TEXT, backup_interval_hours INTEGER,
    backup_retention INTEGER, updated TEXT,
    volume_dev INTEGER, volume_ino INTEGER,      -- durable (st_dev, st_ino) identity of M (§5.4, C6)
    backup_dev INTEGER, backup_ino INTEGER       -- identity of an explicitly chosen B; NULL for M/backups (§7)
);
CREATE TABLE IF NOT EXISTS backup_index (
    mind TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL,      -- 'scheduled' | 'manual' | 'pre-restore' | 'migration-archive'
    created TEXT NOT NULL, bytes INTEGER NOT NULL, verified TEXT, sha256 TEXT,
    PRIMARY KEY (mind, path)
);
CREATE TABLE IF NOT EXISTS storage_journal (             -- migration/restore transaction state
    id TEXT PRIMARY KEY, mind TEXT, operation TEXT,      -- 'migrate' | 'restore' | 'backup'
    state TEXT NOT NULL, detail TEXT, created TEXT NOT NULL, updated TEXT NOT NULL
);
```

`mycelium_root` lives in the catalog, not only in the CLI, so the UI can change it and so Mercury can
read the effective value (§10.3). The CLI flag remains the bootstrap/default. A catalog written by an
earlier build gains the later `storage_settings` columns (`volume_dev`/`volume_ino`,
`backup_dev`/`backup_ino`) with `ALTER TABLE … ADD COLUMN` when it is opened; no row is rewritten.
`backup_root` is only ever stored for a destination the operator explicitly chose: the default
`M/backups` is resolved on read, so a policy that never chose a destination reports `external: false`
rather than a stored path with a null identity (§7).

### 5.3 API additions (Control Room host)

| Route | Verb | Purpose |
| --- | --- | --- |
| `/api/storage` | GET | effective roots, per-mind layout/path/size, last backup, next due, journal state |
| `/api/storage/root` | POST | set/change `M` (validated, dry-run first) |
| `/api/storage/backups` | GET/POST | list (`GET`), policy update (`POST`), `{"action":"backup"}` for *Back up now* |
| `/api/storage/migrate` | POST | `{"dryRun":true}` plan, then `{"mind":…,"confirm":true}` |
| `/api/storage/restore` | POST | `{"mind":…,"archive":…,"confirm":true}` |
| `/api/storage/runtime` | GET/DELETE | inventory; deletion by validated id, never by path |
| `/api/mycelia/<id>/memories` | — | unchanged (Memories relocation is UI-only) |

All mutating routes join `DASHBOARD_WRITES` (`personal/host.py:69-85`) so a personal dashboard refuses
them with the existing message; reads stay open.

### 5.4 Missing-volume detection (D9)

Before any write to `M`, compare `(st_dev, st_ino)` of `M` (and of `M/<slug>`) with the values recorded
in `storage_settings`/manifest, using the pattern already proven in `personal/workspaces.py:208,228`.
On mismatch or on a missing manifest where one is recorded: refuse, mark every affected mind
`unavailable`, and never initialise a catalog or store. The anomaly scanner gains a `volume` kind so
the existing 409 lease check (`personal/host.py:518-523`) covers it too.

The binding proves *which* directory a recorded path resolves to; it does not prove its contents. A
writer with access to `M` can rewrite a store file in place, keeping device and inode, and that
rewrite is not detected here (the manifest member bytes are compared on a gated access, so a
consistent re-write is the documented blind spot, A7). Detection therefore covers naive replacement,
a substituted volume and an empty mountpoint — not an adversary who can already write inside `M`.

---

## 6. Migration contract (store-only)

Transaction per mind, journalled in `storage_journal`, resumable after power loss. Uses the
specification's §5 steps with concrete mechanisms:

1. **Plan** — dry run writes no state: resolve source, target `M/<slug>/`, free space via `statvfs`,
   permissions, conflict check, and the writer inventory in step 2. Output is the operator-visible
   plan (source path, target path, bytes, backup destination, archive destination).
2. **Quiesce** — writers of a store, exhaustively: the host process (`MemoryAccess`, capture,
   `personal/memories.py:682`), background transcript processing (`personal/memory_processing.py`),
   Dream Mode (`personal/dream_work.py`, scheduled by `personal/dream_scheduler.py`), and Mercury
   turns arriving over HTTP (`/simple-chat`, `/native/start`). Barrier: a per-mind write lock in the
   host + refusal of new turns for that mind + wait for the existing single-turn-per-workspace and
   single-flight guarantees; **never** a filesystem-only lock. `[INFERENCE]` One writing process is
   enough of a barrier only because `Library` is the only opener of a store: `store_type(` occurs in
   exactly four places, all in `personal/memories.py` (`:354,457,568,666`), and the auxiliary
   `control-room-memory-worker` runs `personal/memory_models.py`, which holds no store handle.
3. **Copy** — `sqlite3.Connection.backup()` (or `VACUUM INTO`) from a read transaction, on the
   *source*, into `M/<slug>/store.sqlite3`, then `PRAGMA wal_checkpoint(TRUNCATE)` on the source is
   **not** performed (source stays authoritative and untouched). A plain file copy is forbidden: the
   store is WAL-mode SQLite (`-wal`/`-shm` naming, `personal/memories.py:73-82`).
4. **Validate** — `PRAGMA integrity_check`, `PRAGMA application_id`, schema presence (`sqlite_master`
   contains `memories` and the store's own `memory_provenance` table — cf. `_valid_store`
   `personal/memories.py:492-500` and `PROVENANCE_SCHEMA` `:23`), cell/edge counts compared
   against the source, and a side-effect-free recall through the existing open path
   (`self.store_type(path)` + `self.retrieval.setup(store)`, `personal/memories.py:354,457,568,666`).
5. **Write manifest** — §4, after validation.
6. **Switch** — one catalog transaction: `layout='manifest'`, `slug`, `manifest_fingerprint`. Reads
   after this point resolve through the resolver. Exactly one authoritative writable path is
   guaranteed by the lock from step 2 plus the registry flag.
7. **Verify** — reopen through the normal service path; confirm `minds()` reports the new layout and
   the mind is active; perform a recall-only check. No synthetic memories are inserted.
8. **Archive** — move the legacy file to `M/<slug>/archive/legacy-<date>.sqlite3` (same-filesystem
   rename where possible), record it in `backup_index` as `migration-archive`. Never delete. If the
   archive move fails, the mind is still `manifest` and the old file is reported as a leftover — the
   anomaly scanner already surfaces exactly this shape (`personal/memories.py:501`).

Failure matrix (all states must be reachable in tests):

| Interrupted at | Required behaviour |
| --- | --- |
| 3 (copy) | source untouched, target partial removed or ignored; journal `copy` |
| 4 (validate) | source untouched, target kept for diagnosis, journal `invalid` |
| 5→6 (manifest written, registry not) | registry still `legacy`; target marked `unverified`; re-run continues |
| 6 (registry written, archive not) | mind works from `M`; legacy file reported as leftover |
| after 6 | never fall back to the source; never merge; if both were written, freeze and report |

---

## 7. Backup and restore contract

Policy defaults (specification §6): enabled, weekly, retention = latest 3 **verified** archives per
mind, `B/<mind>/mycelium-<date>-<id>.tar.gz`, or `M/<slug>/archive/`-style local folder on a
single-drive system.

Archive contents (explicit allow-list, built from the manifest — never from a directory walk):

```
<id>.sqlite3                 consistent snapshot (backup API, not file copy)
manifest.json
meta.json                    {id, identity, name, format/version, created, bytes,
                              sha256 of each member, completeness, appVersion}
```

Exclusions are structural, not filter-based: `B` is written from the manifest's declared members, so
credentials (`browser-pairing.sqlite3`, `chatgpt-auth.json`), runtime profiles, caches, `ide-tmp`,
`archive/` and any nested backup can never enter an archive even when `M == D`. `[INFERENCE]` This
allow-list design is what makes the specification §3.2 exclusion rules enforceable rather than
advisory.

Backup transaction:

1. Snapshot the store with the SQLite backup API into a temp file in the staging directory under
   the data root (`D`, §3.1).
2. Write the archive as `<name>.partial` (`tarfile` `w:gz`), record member checksums.
3. Verify by extracting into a scratch directory under the data root (`D`), running
   `PRAGMA integrity_check`, comparing memory/edge counts with the live store's read-only counts
   (the pattern already used in `minds()`, `personal/memories.py:389-410`), then removing the
   scratch extraction. Verification never stages on the destination medium, which only ever sees the
   `.partial` file and the final archive (B-3).
4. `rename` `.partial` → final name; insert into `backup_index` with `verified`.
5. Prune only rows recognised in `backup_index`, oldest `verified` first, never the last one, never
   `migration-archive`, never `pre-restore`.

Failure handling: missing/unmounted destination (volume identity check), insufficient space
(pre-flight `statvfs`), verification failure, interrupted capture → error reported, existing valid
archives untouched, destination never silently switched. Scheduling is a single owner in the host
process (a durable next-due cursor, like `dream_scheduler.json`), with a missed-run catch-up that
never overlaps and never wakes a model.

Restore: quiesce (same inventory as §6.2), pre-restore safety snapshot into `B` (kind
`pre-restore`), extract to a staging directory under the data root (`D`), validate, then switch via
the same manifest/registry steps as §6.6-6.7. A restore **replaces** the mind's state; it never
merges and never attaches to a different mind.

**Trust anchor (B-5).** Verification compares an archive against the digest recorded in the catalog's
`backup_index`, and the archive's own `meta.json` digest and proof are recomputed from those same
bytes. There is no second anchor: an archive *and* its index row replaced together are
indistinguishable to the host, and a fresh recovery therefore requires an externally supplied digest.
The UI displays the digest so the operator can keep it off the backup medium.

---

## 8. Settings UI contract

New section in `#settings-view`: **“Mycelium & Storage”**, following the existing panel pattern
(`<h2>` section inside `personal/public/index.html:301‑702`, a `personal/public/<feature>.js` module
loaded with `defer` from `personal/public/index.html:20-26`; the exact init hook follows `memory-settings.js`).
Sub-panels: *Mycelia*, *Backups*, *Runtime files*, *Memories*.

### 8.1 Mycelia

Registered minds (reuse `minds()` via `/api/minds`): name, identity id, layout badge
(`legacy`/`manifest`), path, disk use, disk-use bar; actions: **Migrate** (opens the dry-run plan),
**Open folder** (copy path), **Attach existing** (`--attach` equivalent through the UI), **Detach**
(distinct from delete, specification §4). Anomalies keep their existing dialog (`personal/public/index.html:813`)
and are reachable from here. Deletion stays in the existing destructive flow with the affected
identity, directories and backup consequences shown.

### 8.2 Backups

Global defaults (location, interval, retention) plus per-mind table: resolved destination, last
successful backup, next due, verification status, failures, archive list. Actions: *Back up now*
(progress + result), *Restore*, deliberate archive cleanup. Same-drive operation is allowed and
labelled; physical-drive independence is stated when it cannot be established.

### 8.3 Runtime files

Shows both managed scratch trees (decision D8). **(a) Per-conversation profiles:**
`acp-profiles/…`, `native-profiles/…`, `omp-sdk-profiles/…`; per item: session/conversation id,
runtime, created, last used, measured size, live/idle state. **(b) Per-mind task scratch:**
`scratch/<mind-id>/<timestamp>-<task-id>/` under `D`; per item: mind, task id, created, size,
live/idle state. Classification: *active* (live process or active turn),
*resumable* (sealed checkpoint / continuation owed), *retained* (`ide-tmp` and any pinned item),
*inactive*. Deletion: per item or previewed selection, only `inactive`, only paths validated as
descendants of the managed root, symlink escapes refused; `ide-tmp` and sealed-checkpoint
conversations are never eligible (`personal/cleanup.py:12-16`). The reclamation described in
`PER-PROFILE-TOOLCHAIN-RECLAIM.md` remains the authority for what inside a profile is regenerable;
this panel is the operator surface for it, not a second policy.

### 8.4 Memories (relocation, D6 — capability-preserving)

The existing Workbench Memory view moves into this section **unchanged in function**:

- Search: `GET /api/mycelia/<id>/memories?q=` (lookup semantics of the core's recall; inspection must
  not mutate association weights — the read paths at `personal/public/app.js:270,316` are already
  read-only).
- Inspect: `GET /api/mycelia/<id>/memories/<id>` (cells, links, provenance).
- **Save memory: `POST /api/mycelia/<id>/memories` retained** (`personal/public/app.js:436`).
  The docstring's caution about not *expanding* manual mutation does not authorize removing an
  existing capability; nothing in this stage changes that route or its UI.
- The Workbench Memory view keeps working as an editor surface; *Memory* is the relocated home in
  Settings. Both read the same routes, so no second implementation exists.
- Memory editing and Dream-reviewed correction proposals remain future work (D7) and are not stubbed
  or previewed here.

### 8.5 Mercury (read-only)

Mercury shows the effective Mycelium path, backup policy/status and the last successful backup,
read-only, plus a link that resolves through the actual configured Control Room connection (never a
hardcoded host) to the Control Room storage settings. No second policy, scheduler or registry copy.

#### 8.5.1 Transport (resolved)

Direction is Mercury → Control Room, over the channel that already exists in that direction
(`personal/core_registry.py:66-133`): read the Control Room `browser-pairing.sqlite3` read-only,
derive the HMAC session cookie, present the loopback `Host` header, `GET /api/storage`. Control Room
answers with a projection of `storage_settings` + per-mind status + backup status. On failure Mercury
reports "unavailable" — it never invents defaults. The existing dashboard→Mercury proxy
(`personal/mercury_settings.py`, `/settings/cores|select`) is **not** extended; that proxy carries
Mercury-owned core configuration only.

---

## 9. Non-goals and deferred items

- Moving the Control Room data root (`D`) itself; moving conversation state (`chat-*`) with the mind.
- Per-mind task scratch directories are **in scope** (§8.3, D8), but they live under `D`, not `M`:
  `<data-root>/scratch/<mind-id>/<timestamp>-<task-id>/`. The specification's `<root>/<mind>/tmp/…`
  location is **not** adopted — placing disposable artifacts inside the permanent store would make
  them manifest members and archive contents. The specification's §3.3 intent for confined runs is
  already satisfied by per-conversation `ide-tmp` + `TMPDIR`. `[INFERENCE]` Adopting the
  specification's shape for the profile tree would duplicate `cleanup.py` and contradict the reclaim
  plan.
- Cloud backup destinations (specification §3.2).
- Memory editing, correction proposals, deeper browsing parity.
- Resume-after-rollover semantics for scratch: the stable-scratch guarantee is already provided by
  the per-conversation profile directory; any change there is a follow-up with its own tests.

---

## 10. Architectural conflicts flagged

| # | Conflict | Resolution / recommendation |
| --- | --- | --- |
| C1 | Specification §3.3/§7 "Runtime files" proposes a per-mind `<root>/<mind>/tmp/…` tree; `PER-PROFILE-TOOLCHAIN-RECLAIM.md` (already implemented direction) owns runtime files **per conversation** under `<data-root>/{acp,native,omp-sdk}-profiles`, and `cleanup.py` preserves `ide-tmp` deliberately. Two specs, one lifecycle. | **Decided by the operator 2026-12-21.** Keep the managed per-conversation profiles and their existing lifecycle unchanged. *Additionally* provide per-mind, per-task scratch directories for agent-generated temporary artifacts; both trees are discoverable and manageable in Settings. Disposable runtime files must not sit inside the permanent Mycelium storage, so the task-scratch tree is rooted at `D` (D8, §8.3, §9) and is never a manifest member. **The 47 GB reclamation plan is actioned independently of this contract.** |
| C2 | Specification §3.1 shows `mycelium/ninereeds/{manifest.json,…}` as a `Library` root, but today's root *is* where the catalog lives and every mind file is flat in it (`personal/memories.py:146`). A `mycelium/` root containing `ninereeds/`, `vesta/` cannot initialise a fresh install (`personal/memories.py:148-150` refuses a non-empty root without a catalog). | **Accepted 2026-12-21.** D2/D3: the catalog stays at `D`; `M` contains only the independent, self-describing mind directories; the catalog is created at `D` before any mind directory exists. |
| C3 | Specification §3.2 recommends a separate physical drive for backups, while a Linux external/removable filesystem often cannot satisfy the 0700 requirement for a **live** root (`personal/memories.py:143-145`). | **Accepted 2026-12-21.** Live stores require suitable filesystem semantics and privacy (POSIX modes, single-link files); backup archives may reside on ordinary external drives, **including exFAT**. Encoded in §3.4: such volumes are offered for `B` only, with the limitation stated in the UI. |
| C4 | Specification §7 says "relocate the existing Memories entry … Reuse existing supported functionality"; read literally as an inspector it would drop the existing write route. | **Resolved 2026-12-21.** D6: the whole interface moves, every existing Memories capability preserved (save, search, inspection). Flagged so the change is deliberate, not incidental. |
| C5 | Specification §2 asserts Control Room owns storage policy while §7 has Mercury display it; there is no existing CR→Mercury storage route, and the existing CR→Mercury settings proxy carries Mercury-owned core config. | **Accepted 2026-12-21.** Control Room owns storage configuration; Mercury consumes it read-only through the existing authenticated channel (§8.5.1: the Mercury→CR pairing channel; the CR→Mercury proxy is left alone). |
| C6 | `checked_path` refuses symlinked roots (`personal/memories.py:66-70`), which is a common way to point a stable path at a moved volume. | **Accepted 2026-12-21.** Explicitly selected real paths are preferable to symlink-based relocation: the setup flow resolves real paths and refuses with an explanation, and a symlinked `M` is reported as unsupported rather than silently dereferenced. Missing-volume detection must stay reliable across service restarts and system reboots, so the `(st_dev, st_ino)` identity is persisted durably in `storage_settings` and re-checked before every write (§5.4). |

---

## 11. Acceptance tests (mapped to specification §9)

1. **Two minds + a third**: create minds A, B, then C after `M` is configured; C is `manifest`, A/B are
   `legacy`; rename A (display only) — directory, store, identity id, layout unchanged; name collision
   on the NFKC key rejected.
2. **Reinstall/reattach**: point a fresh `D` at a copy of `M`; both minds discovered by manifest, ids
   preserved, exactly one writable binding, no leak between minds; a store copied without a manifest
   is reported as an orphan with an empty name (today's behaviour, `personal/memories.py:523`).
3. **Deferral**: an installation with `M == D` and no manifest rows behaves exactly as today; the
   upgrade notice appears once and "Later" does not degrade anything.
4. **Migration fixture**: a disposable copy of a store retains memory/edge counts, recall results and
   capture semantics; the registry resolves the new path; `chat-*` stays at `D` and still binds.
5. **Interruption matrix** of §6 — each row asserted, including power-loss simulation via a killed
   process between steps, and "no fallback after new writes".
6. **Volume**: `M` on a different `st_dev` is detected; swapping in an empty directory at the recorded
   `M` refuses to write and reports `unavailable`; an empty mountpoint never yields a new mind.
7. **Backups**: archive of mind A contains exactly the manifest's members (assert the tar member list
   against an explicit expected set, proving credentials and profiles are absent); a corrupt archive
   fails verification and is not indexed; retention keeps the latest 3 verified after a skipped and a
   failed run, and never deletes the last valid one; a restored archive opens and recalls.
8. **Paths**: spaces, Unicode, NFKC/case collisions, Windows reparse behaviour, and the refusal of a
   symlinked root.
9. **Runtime files**: an `ide-tmp` directory and a sealed-checkpoint conversation are not deletable;
   deletion of an `inactive` item removes only the validated subtree; a symlink inside a profile
   cannot escape the managed root.
10. **Mercury**: shows Control Room's effective path/policy read-only; when Control Room is
    unreachable it reports unavailable and mutates nothing; no second schedule exists (assert one
    scheduler instance via `storage_journal`/`backup_index` writers).
11. **Memories relocation**: Save memory, search, and inspection all still work from the Settings
    surface; `POST …/memories` unchanged; inspection produces no association-weight change.
12. **Regression**: existing suites (`personal/tests/`, `tests/`) and installation docs remain valid;
    simulated vs real platform tests recorded honestly.

---

## 12. Sequence

1. **Resolver + manifest** (no behaviour change at `M == D`): §5.1 function, §4 manifest write on
   create/validate, `layout` column, `minds()` reporting. Tests 1, 2, 3, 11 (regression only).
2. **Root configuration + volume guard**: `--mycelium-root`, `storage_settings`, `/api/storage*`,
   first-run and Settings configuration, §5.4 detection. Tests 3, 6, 8.
3. **Backups**: `/api/storage/backups`, transaction, `backup_index`, retention, *Back up now*. Test 7.
4. **Migration**: `storage_journal`, dry-run plan, lock/quiesce, switch, archive. Tests 4, 5.
5. **Runtime files**: inventory + guarded cleanup over the existing profile tree. Test 9.
6. **Settings consolidation**: the section of §8, the Memories relocation, Mercury read-only summary.
   Tests 10, 11.

Each step lands independently and is revertible; step 1 is a prerequisite for 2‑4, and 5 is
independent of all of them.

# Mycelium storage, backups and runtime housekeeping

**Architecture specification — v1.0**  
**Projects:** Control Room (owner), Mercury (consumer)  
**Status:** Approved design direction; implementation and live migration are separate operations.

## 1. Purpose

A Mycelium is a growing, persistent organism, not an application cache. Its identity and accumulated experience must survive the replacement of a core, an application update, a reinstall, or the removal of an interface.

The operator must be able to answer, without investigating implementation details:

- Where does each Mycelium live?
- Where are its backups, and when was the last successful backup?
- Where are an agent's temporary files and other runtime artifacts?
- What can be moved, archived or deleted without breaking the system?

This specification separates durable memory, application/runtime state, and disposable work. It also eliminates duplicate administrative configuration between Control Room and Mercury.

**Design rule: one authoritative place for each kind of data, one owner of its lifecycle, and one discoverable place to manage it.**

## 2. Ownership and authority

Control Room is the authority for Mycelium registration, storage locations, migration, backup policy, restoration and runtime housekeeping. This follows the existing architectural direction of the shared core registry.

Mercury requires a compatible Control Room installation. It consumes the same storage registry and policies, including when its own personal Mycelium is served by a separate host process. Mercury does not maintain a second independent storage policy, migration wizard or backup scheduler.

Ninereeds and Vesta remain separate minds. Sharing infrastructure does not mean sharing identity, memory, conversations or credentials. Each registered mind has:

- A permanent, unique identity, independent of display name and selected core.
- A human-readable, stable folder name and an authoritative storage location.
- A versioned storage manifest containing identity, display name, format/version and relative paths necessary to identify and open the store.
- The binding to the appropriate memory service and authorized consumers/writers.

Reuse existing permanent identity mechanisms where possible; do not mint replacement identities merely to introduce this layout. Names are for navigation, not identity matching. Resolve name collisions safely; renaming a mind does not silently move its directory.

Use the existing authenticated inter-service mechanisms wherever possible. Define one versioned registry/configuration contract, with narrowly scoped status reads and privileged operator actions. Clients must not arbitrarily rewrite each other's paths or memory databases. A registry entry must distinguish an unavailable store from a new store. Loss of connectivity or a missing disk must never initialize an empty replacement Mycelium.

## 3. Directory layout

### 3.1 Persistent Mycelia

The operator chooses a root directory named `mycelium` (or an existing equivalent). For example, on the current Linux host:

```
/mnt/data/
└── mycelium/
    ├── ninereeds/
    │   ├── manifest.json
    │   └── <authoritative Mycelium files>
    └── vesta/
        ├── manifest.json
        └── <authoritative Mycelium files>
```

New minds automatically receive their own directory under this root. The manifest name and shape above describe the proposed contract, not a mandate to change an existing compatible format.

The root is independent of the Git checkout, application installation and runtime profiles. It must not be owned by an uninstaller. The default on a single-drive system is a persistent, user-writable OS-appropriate data location outside the application installation. Do not hardcode Linux paths, usernames, drive letters or a particular number of disks.

Before implementation, inventory the actual Mycelium storage formats and all dependencies. Preserve every file and relationship required to reopen a mind with its original identity, experience, associations, provenance and continuity. Distinguish:

| Data | Owner and lifecycle |
| --- | --- |
| Mycelium durable memory and required indexes/metadata | The registered mind; independently migratable and backed up |
| Conversation/session control, capture receipts, recovery checkpoints | Existing application or service state, with durable references to the same mind; preserve continuity |
| Runtime binaries, dependencies and authentication | Managed application/runtime directories, separate from memory |
| Scratch files, temporary builds, test environments and experimental copies | Managed per-mind task directories |

Do not blindly copy entire application data roots into Mycelium folders. If shared databases contain both memory and operational state, document the dependency and use a supported consistent migration mechanism; avoid unnecessary schema changes. Do not re-ingest or reinterpret memories to move them.

### 3.2 Backup locations

The operator can select a separate local backup root. A different **physical drive** is recommended: another partition on the same disk does not protect against disk failure.

```
<selected backup root>/
├── ninereeds/
│   ├── mycelium-<date>-<id>.tar.gz
│   └── ...
└── vesta/
    └── ...
```

On a single-drive system, default to a clearly marked backup subdirectory in each mind:

```
mycelium/ninereeds/backups/
mycelium/vesta/backups/
```

In the current setup, DATA could hold the live Mycelia and FILES could hold backups, subject to space and permissions checks. These are operator choices, not product defaults.

Do not recommend or introduce cloud storage integration. Backups contain private memories and should be treated accordingly. Use restrictive local permissions where supported and explain limitations on destinations without adequate file-level access controls. Never include credentials simply because they happened to be stored near memory files.

### 3.3 Agent runtime and scratch

Create a predictable, managed workspace for agent-generated temporary material, separate from durable memory:

```
<Control Room managed runtime root>/
├── ninereeds/
│   └── tmp/
│       ├── <timestamp>-<task-id>/
│       │   ├── tests/
│       │   ├── experiments/
│       │   └── ...
│       └── ...
└── vesta/
    └── tmp/
        └── <timestamp>-<task-id>/
```

This is the logical Control Room folder structure. Place the managed runtime root in writable application data by default, not a protected installation directory or accidentally tracked source tree. It may be configurable and may live on the larger data drive. Use an existing safe path mechanism if available.

A task receives a stable scratch directory, including across context rollover, checkpoints and automatic continuation. Use readable timestamps and collision-resistant task identifiers. Show timestamps in the operator's local timezone.

The host creates the directory and exposes its path through the execution context, environment and agent instructions (e.g. a dedicated task-temp variable and appropriate TMPDIR/TMP/TEMP settings). Agents should put temporary test projects, throwaway worktrees, experimental versions, generated intermediate files, build scratch and temporary backup copies there rather than creating unrelated folders around the home directory.

Do not redirect actual project source files, requested deliverables, durable checkpoints, secrets or persistent runtime profiles into disposable scratch. Some third-party tools require their own caches: manage and document these separately, reuse supported dependency installations, and do not duplicate a whole toolchain per conversation unnecessarily. Do not reintroduce a separate Hermes installation or obsolete Hermes store infrastructure to support Mercury.

Both confined and native IDE execution modes must have a usable task directory. Confined execution grants only the required access; native execution retains its existing explicit operator authorization. Scratch conventions and environment variables are **not** a filesystem security boundary for native same-user processes. Never imply that the agent is technically unable to write elsewhere when native execution is enabled.

## 4. Installation and discovery

### New installation

Control Room setup offers a concise storage configuration:

1. Choose a Mycelium location, with a sensible default.
2. If there are existing Mycelia, browse to their location or optionally discover them.
3. Configure backups: location, schedule and number to keep.

Discovery is operator-initiated and bounded to selected roots and known application-specific legacy locations. Do not scan the entire filesystem by default, search unrelated private folders, or silently adopt a database by filename or display name.

Validate discovered identity, supported storage format, and usable files. Preview the mind name, identity, location and action before attaching it. Prevent duplicate registrations, conflicting identities and independent writers to the same store. Unknown/newer incompatible formats require a clear error rather than creation of a replacement store.

Mercury setup detects Control Room and offers to install it if absent or connect to the compatible existing installation. The Control Room setup handles Mycelium selection and backup configuration. Mercury registers or reconnects its own mind using the chosen policy. The user must not configure the same storage settings twice.

### Existing installation

On the first startup after introducing this feature, show a one-time migration notice:

> Mycelia now have independent storage locations so your memories remain accessible even if you update, reinstall or remove an application. We recommend moving your existing Mycelia into one folder. Your memories and identities will remain unchanged.

Offer **Configure and migrate** and **Later**. Display the detected minds, old and proposed paths, estimated space requirements and backup settings before asking for approval.

Deferring preserves existing operation with legacy locations. Once a root is configured, new minds use the new layout while unmigrated minds remain explicitly marked as legacy. Reopen the wizard from Settings; do not repeatedly interrupt startup. Later changes of storage root use the same verified migration procedure.

Uninstalling either application leaves Mycelia and their backups intact by default. Reinstalling can discover and reattach them. Detaching a mind from a service is distinct from deleting its data. Deletion requires a separate explicit operator action with the affected identity, directories and backup consequences clearly shown.

## 5. Safe migration

Migration is a relocation of existing state, not a new memory import. Implement the following recoverable transaction for each mind (or coordinated group if the store requires it):

1. **Plan:** identify all participating hosts, writers, readers, authoritative files, dependent mappings and formats. Check destination permissions, available space, path conflicts, backup exclusions and storage identity. Present the plan; do not mutate live data without consent.
2. **Quiesce:** coordinate all writers, including capture/receipt delivery, Dream/consolidation, association workers, and relevant Mercury services. Drain or durably preserve outstanding operations using current recovery semantics. Lock against overlapping migration, restore or backup.
3. **Copy:** create a staging area on the destination filesystem. Use the store's consistent snapshot mechanism or a fully quiesced copy. SQLite databases and WAL state must be consistent; never copy an independently changing database and assume that it is safe. Retain the original source untouched.
4. **Validate:** check identity, file completeness, supported schema and database integrity. Compare appropriate memory counts, associations, receipts or equivalent store invariants. Check that the new store can be opened and perform side-effect-free recall.
5. **Switch:** finalize the staging location and atomically update authoritative registry/configuration references. Coordinate clients so there is exactly one authoritative writable location. Preserve conversations, mind bindings and recovery pointers.
6. **Verify:** reopen using normal service paths, confirm continuity and successful memory access; verify capture/resume behavior without inserting artificial production memories. Only after successful verification resume normal writes.
7. **Archive:** retire the original from active use into a clearly labeled dated migration archive. Report its location, size and cleanup options. Offer an alternate archive location if space is constrained. Never silently delete it.

Persist a durable migration journal with enough information to resume or roll back after interruption, including power loss. Cross-filesystem copy and finalization must not be treated as a single atomic rename. Prevent double activation or fallback to the original after the new location has acquired writes. If failure occurs after new data has been written, freeze and reconcile rather than automatically discard it.

Track the selected volume where detectable (filesystem/volume identity and store manifest); refuse to write into an empty mountpoint or an unexpectedly substituted removable drive. Do not create a replacement store or silently fall back to the OS disk. Detect conflicting/nested roots and ensure migration archives and scheduled backups are excluded from recursive copies.

No production migration, service restart, source deletion or archive cleanup is authorized by this document alone.

## 6. Backups and restoration

### Policy

Control Room owns a single scheduler and policy for registered minds, including those consumed by Mercury.

| Setting | Recommended default |
| --- | --- |
| Automatic backups | Enabled |
| Frequency | Weekly |
| Retention | Latest 3 successfully verified backups **per mind** |
| Destination | Separate physical drive if available; otherwise local per-mind backups folder |
| Archive format | Portable compressed archive, e.g. tar.gz |

All settings are configurable. Retention is count-based rather than a rigid expiry date: three successful weekly snapshots are kept, even if a scheduled run is missed. Do not delete the last valid backup merely because it is old. Migration archives are separate from routine backup retention.

Use a portable, persistent schedule. After downtime, perform a missed backup when practical, without launching overlapping jobs or unnecessary repeating agent/model calls. Report the next due time and actual last successful backup.

### Backup transaction

- Capture a consistent snapshot of the authoritative data and identity manifest using the store's supported mechanism or a coordinated short writer barrier.
- Exclude backups themselves, scratch, transient caches, unrelated application state and secrets. Include all data needed to restore the mind, not merely the most obvious database file.
- Write to a uniquely named partial archive on the chosen destination. Record identity, format/version, timestamp, completeness and checksums.
- Verify the archive, extraction safety and database/store integrity using a temporary verification location. Publish only a completed verified archive.
- Only after a new backup succeeds, prune the oldest excess verified backups for that specific mind. Pruning must act on recognized backup artifacts, never arbitrary files.
- On missing/unmounted destination, insufficient space, verification failure or interrupted capture, report the error and preserve existing valid backups. Do not silently switch destinations.

Offer **Back up now** and show progress/result, last success, destination, archive size and verification status. Recommend a different physical drive, but do not prevent same-drive operation. Report when physical-drive independence cannot be established.

### Restore

Offer a restore action from the configured backup list or a deliberately selected archive. Verify identity, format, checksums and contents before presenting a confirmation. Quiesce the relevant writers, retain a pre-restore safety copy if replacing an existing mind, then stage, validate and activate the restored store using the same recovery guarantees as migration.

Restoring an older snapshot replaces the selected historical state; do not automatically merge it with newer memories or attach it to a different mind. On failure, preserve both the archive and recoverable original. The same format should support reattachment after application reinstall.

## 7. Settings and user interface

### Control Room — Settings → Mycelium & Storage

Use the existing settings navigation and visual language. Centralize the following in one readily discoverable area, rather than introducing independent dashboards for every subsystem.

**Mycelia**

- Registered minds: name, current path, identity/status and disk use.
- Default root for new minds; configure or migrate an existing location.
- Browse/discover/attach and detach existing minds.
- Open or copy the corresponding folder path.

**Backups**

- Global/default backup location, weekly interval and retention count.
- Per-mind status and actual resolved paths.
- Clear same-drive recommendation, last successful backup, next scheduled run, failures and backup list.
- Back up now, restore, and deliberate archive cleanup.

**Runtime files**

- Show the managed root, per-mind task directories, creation/last-used time, measured size and associated task where available.
- Distinguish active, resumable, pinned/retained, and inactive items.
- Inspect/open directories or delete eligible inactive items individually or in a previewed selection.
- Never delete files belonging to active/resumable sessions, memory stores or unrelated projects. Use registered, host-validated paths and refuse symlink/reparse-point escapes. Never infer safety solely from modification time. Require confirmation before removing runtime artifacts.
- Existing scattered directories are not automatically reclaimed by this feature. They require a separate inventory and verification.

**Memories**

Relocate the existing Memories entry into this settings area, preserving the ability to inspect recorded memories. The intended interface supports search and navigation using the same lookup semantics as the core's recall mechanism, without creating new experiences or mutating association weights as a side effect of inspection. Reuse existing supported functionality initially; deeper browsing parity can follow separately.

Do not add a direct memory editor or expand manual memory mutation. A later enhancement may allow a user to propose a corrected memory and explain the reason, with a pending suggestion reviewed during Dream Mode by the core (accept or close, with provenance). That is explicitly outside this implementation.

### Mercury — Settings

Show effective Mycelium path and backup policy/status read-only, plus a link to the authoritative Control Room settings page. Resolve the link through the actual configured Control Room connection, not a hardcoded host address. If settings cannot be retrieved, clearly report that they are unavailable.

No second configuration screen, copy of registry state that can independently diverge, or second backup scheduler. This matches how both interfaces consume the central core registry.

## 8. Implementation sequence

Use small, independently tested changes rather than one large rewrite. Keep legacy installations functional until their operator chooses migration.

1. **Inventory and contract:** map actual stores, identities, readers/writers, services, recovery paths, existing backup facilities, and settings/API mechanisms in both repositories. Identify all state which must accompany a Mycelium. Document the concrete compatibility plan and any deviations from this design.
2. **Registry and creation:** implement the central storage authority, manifest/discovery contract and deterministic new-mind layout. Keep legacy bindings working. Establish the Mercury integration contract.
3. **Migration and recovery:** implement dry-run, staging, coordination, validation, switching, archival and interrupted-operation recovery. Test on disposable copies of representative stores, including a personal Mercury consumer.
4. **Backups and restore:** implement scheduling, verified archives, safe retention, manual backup, and recovery. Avoid duplicate scheduling across multiple host processes.
5. **Managed runtime files:** introduce task-root creation and propagation, stable lifetime across continuation, inventory, and guarded cleanup. Verify compatibility with both execution modes.
6. **Settings and onboarding:** expose the centralized controls, upgrade notice, existing-memory discovery, read-only Mercury summary/link, and relocate the Memories entry. Update install/reinstall/uninstall documentation.

Use existing mechanisms wherever feasible. Linux and Windows must be supported for path selection, storage and backups independently of which particular agent runtimes are currently available on each OS. Do not assume Bash, systemd or Linux mount paths are universal interfaces.

## 9. Acceptance criteria

Tests must cover at least:

- Creation of two separate minds and a third new one; name collisions and identity persistence across renaming/core changes.
- Registration and reattachment after reinstall; no cross-mind leakage or duplicate writable identity.
- Existing installations continue operating when migration is deferred.
- A migrated fixture retains memory, recall, capture and continuation semantics; Control Room and Mercury resolve the new authoritative location.
- Interrupted copy, corrupt destination, low space, failed activation, and restart recovery do not lose original or newly written state.
- Missing/replaced storage volumes do not create an empty Mycelium or silently consume the root disk.
- A restored archive is usable; archives contain no recursive backups. Three-backup retention survives skipped or failed schedules without deleting the last good copy.
- Separate-drive and single-drive policies; paths with spaces, Unicode, case collisions, and relevant Windows path/reparse-point behavior.
- A task keeps its scratch path across rollover; active or resumable directories cannot be removed, and cleanup cannot traverse outside managed roots.
- Mercury settings reflect Control Room settings without independent mutation or duplicate scheduled jobs.
- Existing regression suites and installation documentation remain valid. Record simulated versus real platform tests honestly.

## 10. Deployment boundary

This document commissions the design and implementation of the feature, **not a migration of the operator's live system**.

Work against fixtures and disposable stores; preserve unrelated working-tree changes. Make focused local commits, run relevant regression suites, and report the concrete storage contract, changes, checks, remaining limitations and a staged rollout plan.

Ask for approval before deploying, restarting production services, operating on live Mycelia, deleting existing data, or publishing commits. The first real migration should display an exact plan, including both minds, their verified paths, backup destination and expected disk usage.

The end state is simple: uninstalling an interface is not the same as losing a mind; changing a core is not the same as changing identity; and cleaning up an agent's temporary work does not require a forensic investigation of the user's home directory.
